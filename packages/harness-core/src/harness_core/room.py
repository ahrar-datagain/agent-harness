"""Who may start heavy work on this machine.

One decision at a time is made under the gate, a file lock that is held only while one caller decides. The
decision charges cores, memory and disk together against a ceiling that belongs to the machine. What holds
the room afterwards is the run itself (`harness_core.run_service`), for exactly as long as it lives.
"""

import errno
import fcntl
import json
import math
import os
import re
import secrets
import sys
import threading
import time
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any, Final, Literal, cast

from harness_core import files, host, paths
from harness_core.errors import HarnessError
from harness_core.run_service import (
    GIB,
    START_S,
    Outcome,
    Run,
    Services,
    Size,
    Started,
    UserServices,
    begin,
    directly,
    elapsed,
    follow,
    inside,
    sweep,
    umask,
    unheld,
)

type Purpose = Literal["release", "hand-in", "check"]
PURPOSES: Final[tuple[Purpose, ...]] = ("release", "hand-in", "check")
WINDOW_S: Final = 0.5
STALE_S: Final = 10.0
USER_SLICE: Final = Path(f"/sys/fs/cgroup/user.slice/user-{os.getuid()}.slice")
_DISK_WAIT: Final = Path("/proc/pressure/io")
_BOOT: Final = Path("/proc/sys/kernel/random/boot_id")
_TICKET: Final = re.compile(r"([012])-(\d{12})-[0-9a-f]{16}")
_LABEL: Final = re.compile(r"[A-Za-z0-9 ._:/@+-]{0,80}")


@dataclass(frozen=True)
class Ceiling:
    """What this machine gives to all runs together. It belongs to the machine, never to a caller."""

    size: Size
    pause: Path
    configured: bool
    max_load: float | None = None
    keep_memory: int = 0
    keep_disk: int = 0
    only_on: str = ""
    keep_idle: float = 0
    disk_wait: float | None = None


@dataclass(frozen=True)
class Reading:
    """One look at the machine. `idle` is processor time since boot, so two looks give a rate."""

    at: float
    idle: float
    cpus: int
    memory: int
    load: float
    disk: int
    usage: Mapping[str, int]
    disk_wait: float = 0.0


def cpu_ids(text: str) -> frozenset[int]:
    """The processors named by a list such as `20-31` or `0,2,4-7`. Empty if it is no such list."""
    found: set[int] = set()
    for part in text.split(","):
        match = re.fullmatch(r"(\d{1,4})(?:-(\d{1,4}))?", part)
        if match is None or int(match[2] or match[1]) < int(match[1]):
            return frozenset()
        found.update(range(int(match[1]), int(match[2] or match[1]) + 1))
    return frozenset(found)


def ceiling(config: paths.HarnessPaths) -> Ceiling:
    """Read `[room]` in host.toml. Without it a quarter of the machine is given, so no setting is needed."""
    cpus = os.cpu_count() or 1
    memory = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
    state = config.state
    disk = os.statvfs(next(at for at in (state, *state.parents) if at.exists()))
    space = 1_000_000  # Work may lie on another file system. That one is looked at when a run asks.
    pause = config.home / "check-room/pause"
    doc = host.settings(config)
    if "room" not in doc:
        size = Size(max(1, cpus // 4), memory // 4, disk.f_bavail * disk.f_frsize // 4)
        return Ceiling(size, pause, configured=False)
    row = doc["room"]
    numbers = {
        "cores": (1, cpus),
        "memory_gb": (1, memory / GIB),
        "disk_gb": (0, space),
        "max_load": (1, 1_000_000),
        "keep_free_memory_gb": (0, memory / GIB),
        "keep_free_disk_gb": (0, space),
        "keep_idle_cores": (0, cpus),
        "max_disk_wait": (1, 100),
    }
    if not isinstance(row, dict):
        raise HarnessError("room_settings_invalid", detail={"key": "room"})
    room = cast(dict[str, Any], row)
    for key in room:
        if key not in numbers and key not in ("pause_file", "only_on_cpus"):
            raise HarnessError(
                "room_settings_invalid", detail={"key": "unknown_setting"}
            )
    for key, (least, most) in numbers.items():
        value = room.get(key)
        if value is None:
            if key in ("cores", "memory_gb", "disk_gb"):
                raise HarnessError(
                    "room_settings_invalid", detail={"key": key, "reason": "missing"}
                )
            continue
        whole = type(value) is int or (type(value) is float and key != "cores")
        if not whole or not least <= value <= most:
            raise HarnessError(
                "room_settings_invalid", detail={"key": key, "reason": "out_of_range"}
            )
    if "max_disk_wait" in room and not _DISK_WAIT.exists():
        # Never a limit that is set and not looked at.
        why = {"key": "max_disk_wait", "reason": "not_measured_by_this_kernel"}
        raise HarnessError("room_settings_invalid", detail=why)
    if "pause_file" in room:
        text = room["pause_file"]
        good = type(text) is str and text.startswith(("/", "~/"))
        if not good or not text.isprintable():
            raise HarnessError("room_settings_invalid", detail={"key": "pause_file"})
        pause = config.home / text[2:] if text.startswith("~/") else Path(text)
    only_on = room.get("only_on_cpus", "")
    if "only_on_cpus" in room:
        ids = cpu_ids(only_on) if type(only_on) is str else frozenset[int]()
        if len(ids) < room["cores"] or max(ids) >= cpus:
            raise HarnessError("room_settings_invalid", detail={"key": "only_on_cpus"})
        cpus = len(ids)
    # A run of the full size has to be able to start when nobody else is there. Otherwise it would wait for ever.
    for part, kept, most in (
        ("memory_gb", "keep_free_memory_gb", numbers["memory_gb"][1]),
        ("cores", "keep_idle_cores", cpus),
        ("cores", "", room.get("max_load", math.inf)),
    ):
        if room[part] + room.get(kept, 0) > most:
            why = {"key": part, "with": kept or "max_load", "reason": "never_met"}
            raise HarnessError("room_settings_invalid", detail=why)
    return Ceiling(
        Size(room["cores"], int(room["memory_gb"] * GIB), int(room["disk_gb"] * GIB)),
        pause,
        configured=True,
        max_load=room.get("max_load"),
        keep_memory=int(room.get("keep_free_memory_gb", 0) * GIB),
        keep_disk=int(room.get("keep_free_disk_gb", 0) * GIB),
        only_on=only_on,
        keep_idle=room.get("keep_idle_cores", 0),
        disk_wait=room.get("max_disk_wait"),
    )


def idle_ticks(stat: str, only: frozenset[int]) -> int:
    """Idle time since boot of these processors, or of all. Waiting for a disk leaves a core free for others."""
    rows = [line.split() for line in stat.splitlines() if line.startswith("cpu")]
    names = {f"cpu{number}" for number in only} or {"cpu"}
    return sum(int(row[4]) + int(row[5]) for row in rows if row[0] in names)


def disk_wait(text: str) -> float:
    """The share of the last minute, in percent, in which somebody waited for a disk."""
    return float(text.split("avg60=", 1)[1].split()[0])


def read_machine(
    folder: Path, runs: Sequence[Run], cpus: frozenset[int] = frozenset()
) -> Reading:
    lines = Path("/proc/meminfo").read_text().splitlines()
    available = next(int(x.split()[1]) for x in lines if x.startswith("MemAvailable:"))
    disk = os.statvfs(folder)
    return Reading(
        at=time.monotonic(),
        idle=idle_ticks(Path("/proc/stat").read_text(), cpus)
        / os.sysconf("SC_CLK_TCK"),
        cpus=len(cpus) or os.cpu_count() or 1,
        memory=available * 1024,
        load=os.getloadavg()[0],
        disk=disk.f_bavail * disk.f_frsize,
        usage={run.unit: run.cpu_ns for run in runs},
        disk_wait=disk_wait(_DISK_WAIT.read_text()) if _DISK_WAIT.exists() else 0.0,
    )


def idle_cores(before: Reading, now: Reading) -> float:
    span = now.at - before.at
    return max(0.0, now.idle - before.idle) / span if span > 0 else 0.0


def obstacle(
    ask: Size,
    limits: Ceiling,
    runs: Sequence[Run],
    before: Reading,
    now: Reading,
    minute: float | None = None,
) -> str:
    """Why this run may not start now, or an empty text. All of it is charged in one decision.

    A running job was promised its whole size. What it does not use yet looks free in every
    reading, so it is taken off before anybody else is let in.
    """
    held = [run for run in runs if run.alive]
    if sum(run.size.cores for run in held) + ask.cores > limits.size.cores:
        return "cores_taken"
    if sum(run.size.memory for run in held) + ask.memory > limits.size.memory:
        return "memory_taken"
    if sum(run.size.disk for run in held) + ask.disk > limits.size.disk:
        return "disk_taken"
    # What a run uses of its memory and disk already is counted twice. That errs on the full side.
    if (
        now.memory - sum(run.size.memory for run in held) - ask.memory
        < limits.keep_memory
    ):
        return "memory_in_use"
    # Also what runs on another file system were promised: two that look different can share their free space.
    if now.disk - sum(run.size.disk for run in held) - ask.disk < limits.keep_disk:
        return "disk_in_use"
    if limits.max_load is not None:
        # The one-minute load has seen a run of this age only in part.
        unseen = sum(run.size.cores * math.exp(-run.age / 60) for run in held)
        if now.load + unseen + ask.cores > limits.max_load:
            return "load_limit"
    if limits.disk_wait is not None and now.disk_wait > limits.disk_wait:
        return "disk_wait_limit"
    if limits.keep_idle:
        if minute is None:
            return "minute_unknown"
        # The last minute has seen a run of this age only in part.
        unseen = sum(run.size.cores * max(0.0, 1 - run.age / 60) for run in held)
        if minute - unseen - ask.cores < limits.keep_idle:
            return "idle_limit"
    span = now.at - before.at
    if not WINDOW_S <= span <= STALE_S:
        return "measuring"
    expected = 0.0
    for run in held:
        used = now.usage.get(run.unit, 0) - before.usage.get(run.unit, 0)
        rate = used / 1e9 / span if run.unit in before.usage else 0.0
        expected += max(0.0, run.size.cores - rate)
    if idle_cores(before, now) - expected < ask.cores:
        return "cores_in_use"
    return ""


def against_sessions(user: Path) -> float | None:
    """How many times the share of a login session a run gets on a core they both want. None if unreadable.

    A run gives way only inside its own service manager. Outside, the manager as a whole competes.
    """
    try:
        weight = int((user / f"user@{os.getuid()}.service/cpu.weight").read_text())
    except OSError, ValueError:
        return None
    sessions = [100]  # What a session gets unless somebody sets it.
    for path in user.glob("session-*.scope/cpu.weight"):
        try:
            sessions.append(int(path.read_text()))
        except OSError, ValueError:
            continue  # It has just ended.
    return weight / min(sessions)


class Room:
    def __init__(
        self,
        config: paths.HarnessPaths,
        *,
        services: Services | None = None,
        read: Callable[[Path, Sequence[Run]], Reading] | None = None,
    ) -> None:
        if sys.platform != "linux":
            raise HarnessError("room_no_manager", detail={"reason": "not_linux"})
        self.folder = files.ensure_private_dir(
            config.state / "room" / "1", base=config.state
        )
        for name in ("waiting", "runs"):
            files.ensure_private_dir(self.folder / name, base=config.state)
        self.runs = self.folder / "runs"
        self.config, self.given = config, (services, read)
        self.settle()

    def settle(self) -> None:
        """Read what this machine gives now. Whoever waits does it again before each decision."""
        services, read = self.given
        self.limits = ceiling(self.config)
        # Where a run may be: where its caller is kept, and where this machine wants runs. Counted, started and
        # measured on the same processors.
        self.cpus = frozenset(os.sched_getaffinity(0))
        if self.limits.only_on:
            self.cpus &= cpu_ids(self.limits.only_on)
        self.services: Services = services or UserServices(self.folder, self.cpus)
        self.read = read or partial(read_machine, cpus=self.cpus)

    def _possible(self, size: Size, cwd: Path) -> None:
        """Refuse what this machine could never give, so that nobody waits for it."""
        if not cwd.is_dir():
            raise HarnessError("room_no_such_folder", paths=[cwd])
        most = self.limits.size
        if (
            size.cores > most.cores
            or size.memory > most.memory
            or size.disk > most.disk
        ):
            raise HarnessError("room_too_large", detail={**most.shown()})
        if size.cores > len(self.cpus):
            # None at all when the caller and the machine exclude each other.
            why = {"cores": size.cores, "processors": len(self.cpus)}
            raise HarnessError("room_too_few_processors", detail=why)
        disk = os.statvfs(cwd)
        if size.disk + self.limits.keep_disk > disk.f_blocks * disk.f_frsize:
            why = {"disk_gb": round(disk.f_blocks * disk.f_frsize / GIB, 2)}
            raise HarnessError("room_disk_never_enough", detail=why)

    # --- the gate -------------------------------------------------------------------------------------------------

    @contextmanager
    def _gate(self) -> Generator[None]:
        with files.exclusive_lock(self.folder / "gate", timeout_s=6 * START_S):
            yield

    @contextmanager
    def _pause(self) -> Generator[bool]:
        """Whether no other project holds our starts. The file stays locked until the start is over."""
        path = self.limits.pause
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
        except OSError as error:
            raise HarnessError(
                "room_pause_unreadable",
                paths=[path],
                detail={"errno": errno.errorcode.get(error.errno or 0, "E0")},
            ) from None
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
                return
            except OSError as error:
                raise HarnessError(
                    "room_pause_unreadable",
                    paths=[path],
                    detail={"errno": errno.errorcode.get(error.errno or 0, "E0")},
                ) from None
            yield True
        finally:
            os.close(fd)

    def await_pause(
        self, wait: float, stop: threading.Event, tell: Callable[[str], None]
    ) -> Outcome | None:
        """Wait until no other project holds our starts, before anything of ours begins here. None means go on."""
        asked = time.monotonic()
        while True:
            self.settle()
            with self._pause() as free:
                if free:
                    return None
            if stop.is_set():
                return Outcome("cancelled", waited_s=elapsed(asked))
            left = asked + wait - time.monotonic()
            if left <= 0:
                return Outcome("no_room", reason="paused", waited_s=elapsed(asked))
            tell("paused")
            stop.wait(min(1.0, left))

    def _minute(self, now: Reading) -> float | None:
        """Cores idle on average over the last minute, from what callers have seen. Only under the gate.

        Each look is kept for two minutes, so a line that moves need not measure anew. None until one is a minute old.
        """
        path, boot = self.folder / "looks", _BOOT.read_text().strip()
        # Callers that are kept to different processors look at different ones.
        mine = ",".join(map(str, sorted(self.cpus)))
        every: dict[str, list[tuple[float, float]]] = {}
        try:
            kept = json.loads(path.read_text())
            if kept["boot"] == boot:
                for cpus, seen in kept["looks"].items():
                    looks = [(float(at), float(idle)) for at, idle in seen]
                    every[cpus] = [x for x in looks if 0 <= now.at - x[0] <= 120]
        except OSError, ValueError, LookupError, TypeError, AttributeError:
            every = {}
        looks = every.setdefault(mine, [])
        if not looks or now.at - looks[-1][0] >= 5:
            looks.append((now.at, now.idle))
            row = {"boot": boot, "looks": {k: v for k, v in every.items() if v}}
            files.atomic_write(path, json.dumps(row).encode())
        old = [look for look in looks if now.at - look[0] >= 60]
        return (now.idle - old[-1][1]) / (now.at - old[-1][0]) if old else None

    # --- the line -------------------------------------------------------------------------------------------------

    @contextmanager
    def _ticket(self, purpose: Purpose) -> Generator[Path]:
        """A numbered place in line, held by a lock of the waiting process itself."""
        line = self.folder / "waiting"
        with self._gate():
            taken = [
                int(match[2])
                for name in os.listdir(line)
                if (match := _TICKET.fullmatch(name))
            ]
            number = max(taken, default=0) + 1
            path = line / (
                f"{PURPOSES.index(purpose)}-{number:012d}-{secrets.token_hex(8)}"
            )
            fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield path
        finally:
            path.unlink(missing_ok=True)
            os.close(fd)

    def _ahead(self, mine: Path) -> Path | None:
        """The nearest living caller before this one. Dead ones are cleared. Only under the gate."""
        names = sorted(
            name for name in os.listdir(mine.parent) if _TICKET.fullmatch(name)
        )
        if mine.name not in names:
            raise HarnessError("room_place_lost")
        for name in reversed(names[: names.index(mine.name)]):
            path = mine.parent / name
            if not unheld(path):
                return path
            path.unlink(missing_ok=True)
        return None

    # --- one run --------------------------------------------------------------------------------------------------

    def run(
        self,
        argv: Sequence[str],
        *,
        size: Size,
        purpose: Purpose,
        limit: float,
        wait: float,
        label: str = "",
        cwd: Path,
        env: Mapping[str, str],
        cancelled: threading.Event | None = None,
        tell: Callable[[str], None] = lambda _reason: None,
    ) -> Outcome:
        if not argv or not all(argv[:1]) or any("\0" in word for word in argv):
            raise HarnessError("room_command_invalid")
        if not _LABEL.fullmatch(label):
            raise HarnessError("room_label_invalid")
        if not (math.isfinite(limit) and limit > 0 and wait >= 0):
            raise HarnessError("room_time_invalid")
        self._possible(size, cwd)
        stop = cancelled or threading.Event()
        if inside(self.services.place):
            return directly(argv, limit, cwd, env, stop)
        # The first look is taken on joining the line, so the front need not start by measuring.
        # Without a manager this also refuses at once, before anybody waits.
        before = self.read(cwd, self.services.runs())
        job = {
            "argv": list(argv),
            "cwd": str(cwd),
            "env": dict(env),
            "umask": umask(),
            "limit": limit,
        }
        asked = time.monotonic()
        started: Started | None = None
        reason = ""
        with self._ticket(purpose) as ticket:
            while started is None:
                if stop.is_set():
                    return Outcome("cancelled", waited_s=elapsed(asked))
                with self._gate():
                    ahead = self._ahead(ticket)
                    if ahead is None:
                        reason, before, started = self._front(
                            job, size, purpose, label, stop, before
                        )
                    else:
                        reason = "in_line"
                if started is not None:
                    break
                if stop.is_set():
                    continue
                left = asked + wait - time.monotonic()
                if reason != "measuring" and left <= 0:
                    return Outcome("no_room", reason=reason, waited_s=elapsed(asked))
                tell(reason)
                if ahead is not None:
                    _until_gone(ahead, left, stop)
                else:
                    stop.wait(WINDOW_S if reason == "measuring" else min(1.0, left))
        return follow(self.services, self.runs, started, stop, waited=elapsed(asked))

    def _front(
        self,
        job: Mapping[str, Any],
        size: Size,
        purpose: Purpose,
        label: str,
        stop: threading.Event,
        before: Reading,
    ) -> tuple[str, Reading, Started | None]:
        """One decision of the first in line, under the gate: with what this machine says now, not when it began to wait."""
        cwd, cpus = Path(job["cwd"]), self.cpus
        self.settle()
        self._possible(size, cwd)
        with self._pause() as free:
            if not free:
                return "paused", before, None
            runs = self.services.runs()
            now = self.read(cwd, runs)
            if self.cpus != cpus:
                # The first look was at other processors.
                return "measuring", now, None
            minute = self._minute(now) if self.limits.keep_idle else None
            reason = obstacle(size, self.limits, runs, before, now, minute)
            if now.at - before.at >= WINDOW_S:
                before = now
            if reason or stop.is_set():
                return reason, before, None
            sweep(self.services, self.runs, runs)
            asked = (job, size, purpose, label, stop)
            return "", before, begin(self.services, self.runs, *asked)

    def view(self) -> dict[str, Any]:
        """What `harness machines` shows. One call to the manager, two looks at the machine."""
        runs = self.services.runs()
        before = self.read(self.folder, runs)
        time.sleep(WINDOW_S)
        now = self.read(self.folder, runs)
        held = [run for run in runs if run.alive]
        waiting = sorted(
            (match[1], name)
            for name in os.listdir(self.folder / "waiting")
            if (match := _TICKET.fullmatch(name))
            and not unheld(self.folder / "waiting" / name)
        )
        with self._pause() as free:
            paused = not free
        known = {run.name for run in held}
        return {
            "ceiling": self.limits.size.shown(),
            "configured": self.limits.configured,
            "only_on_cpus": self.limits.only_on,
            "against_sessions": against_sessions(USER_SLICE),
            "taken": {
                "cores": sum(run.size.cores for run in held),
                "memory_gb": round(sum(run.size.memory for run in held) / GIB, 2),
                "disk_gb": round(sum(run.size.disk for run in held) / GIB, 2),
            },
            "machine": {
                "cores": now.cpus,
                "idle_cores": round(idle_cores(before, now), 1),
                "load": round(now.load, 1),
                "memory_free_gb": round(now.memory / GIB, 1),
                "disk_free_gb": round(now.disk / GIB, 1),
                "disk_wait": round(now.disk_wait, 1),
            },
            "paused": paused,
            "runs": [
                {
                    "run": run.name,
                    "for": run.purpose,
                    "label": run.label,
                    **run.size.shown(),
                    "state": run.state,
                    "since_s": round(run.age),
                }
                for run in held
            ],
            "waiting": [PURPOSES[int(rank)] for rank, _name in waiting],
            "leftovers": sorted(
                name
                for name in os.listdir(self.runs)
                if name not in known and unheld(self.runs / name)
            ),
        }


def _until_gone(path: Path, left: float, stop: threading.Event) -> None:
    """Watch one caller, not the line. Whoever wakes decides again from the start."""
    until = time.monotonic() + left
    while time.monotonic() < until and not stop.wait(0.25):
        if unheld(path):
            return
