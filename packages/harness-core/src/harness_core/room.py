"""Who may start heavy work on this machine.

One decision at a time is made under the gate, a file lock that is held only while one caller decides. The
decision charges cores, memory and disk together against a ceiling that belongs to the machine. What holds
the room afterwards is the run itself. A private checkout being removed still holds its disk.
"""

import errno
import fcntl
import json
import math
import os
import re
import secrets
import sys
import time
from collections.abc import Callable, Collection, Generator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from functools import cache, partial
from pathlib import Path
from typing import Any, Final, cast

from harness_core import disk_said, files, host, listener_cost, paths
from harness_core.errors import HarnessError
from harness_core.run_service import (
    GIB,
    LEAST,
    START_S,
    Ask,
    Outcome,
    Purpose,
    Run,
    Services,
    Size,
    Started,
    Stop,
    UserServices,
    begin,
    elapsed,
    follow,
    nothing,
    outside,
    sweep,
    unheld,
    unknown,
    way_out,
)

# The order in every line. A look is what nobody has started by hand.
PURPOSES: Final[tuple[Purpose, ...]] = ("release", "hand-in", "check", "look")
WHY: Final = {
    "in_line": "others are before this one",
    "paused": "another project holds the pause file of this machine",
    "cores_taken": "the cores for runs are taken",
    "memory_taken": "the memory for runs is taken",
    "disk_taken": "the disk space for runs is taken",
    "cores_in_use": "too few cores are idle",
    "memory_in_use": "too little memory is free",
    "disk_in_use": "too little disk space is free",
    "disk_unavailable": "the configured backing volume cannot be measured",
    "load_limit": "the load limit of this machine is reached",
    "disk_wait_limit": "too much waiting for the disk in the last minute",
    "idle_limit": "too few cores were idle over the last minute",
    "minute_unknown": "the last minute is not measured yet",
    "settings_invalid": "host.toml is not valid at this moment",
    "run_unknown": "nobody can say what one of the runs takes. `harness machines --details` says which, and what ends it",
}
"""What a run waits for, in words, by the reason that it hears."""
WINDOW_S: Final = 0.5
STALE_S: Final = 10.0
USER_SLICE: Final = Path(f"/sys/fs/cgroup/user.slice/user-{os.getuid()}.slice")
OFF: Final = "off"
# All of them have to be there. Those for which a machine wants no limit are "off". The last one is only a mark: without
# it the file was cut off, perhaps in the middle of the number before it.
SETTINGS: Final = (
    "cores",
    "memory_gb",
    "disk_gb",
    "max_load",
    "keep_idle_cores",
    "max_disk_wait",
    "keep_free_memory_gb",
    "keep_free_disk_gb",
    "only_on_cpus",
    "pause_file",
    "end",
)
# Optional. A machine that says `false` takes no part in a set that is shared out to several.
SHARED: Final = "shared_sets"
# And this one: words for what this machine has that not every one has, such as a small database. A run asks for them.
CAN: Final = "can"
WORD: Final = re.compile(r"[a-z][a-z0-9-]{0,31}")
# Some of a core is always at work, also on a machine with nothing to do. So much counts as idle for whoever needs all.
NOISE: Final = 0.5
_ONLINE: Final = Path("/sys/devices/system/cpu/online")
_DISK_WAIT: Final = Path("/proc/pressure/io")
_GROUPS: Final = Path("/sys/fs/cgroup")
_UNITS: Final = (Path.home() / ".config/systemd/user", Path(f"/run/user/{os.getuid()}/systemd/transient"), *(Path(at, "systemd", of) for of in ("user", "system") for at in ("/etc", "/run", "/usr/lib")))  # fmt: skip
_CAN_WAIT: Final = re.compile(r"^IOSchedulingClass=(idle|3)\s*$", re.MULTILINE)
_BOOT: Final = Path("/proc/sys/kernel/random/boot_id")
_TICKET: Final = re.compile(r"([0-3])-(\d{12})-[0-9a-f]{16}")
_CLEANING: Final = re.compile(r"cleaning-([0-9a-f]{16})-(\d+)")
_LABEL: Final = re.compile(r"[A-Za-z0-9 ._:/@+-]{0,80}")


@dataclass(frozen=True)
class Ceiling:
    """What this machine gives to all runs together. It belongs to the machine, never to a caller."""

    size: Size
    pause: Path | None
    max_load: float = math.inf
    keep_memory: int = 0
    keep_disk: int = 0
    only_on: str = ""
    keep_idle: float = 0
    disk_wait: float = math.inf
    shared_sets: bool = True
    can: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Reading:
    """One look at the machine. `idle` is processor time since boot, so two looks give a rate."""

    at: float
    idle: float
    cpus: int
    memory: int
    load: float
    disk: int | None
    usage: Mapping[str, int]
    disk_wait: float = 0.0
    disk_total: int | None = None


def cpu_ids(text: str) -> frozenset[int]:
    """The processors named by a list such as `20-31` or `0,2,4-7`. Empty if it is no such list."""
    found: set[int] = set()
    for part in text.split(","):
        match = re.fullmatch(r"(\d{1,4})(?:-(\d{1,4}))?", part)
        if match is None or int(match[2] or match[1]) < int(match[1]):
            return frozenset()
        found.update(range(int(match[1]), int(match[2] or match[1]) + 1))
    return frozenset(found)


def _limit(room: Mapping[str, Any], key: str, least: float, most: float) -> float:
    """One number, or infinity for a limit that nobody wants."""
    if room[key] == OFF and key not in ("cores", "memory_gb", "disk_gb"):
        return math.inf
    value: Any = room[key]
    good = type(value) is int or (type(value) is float and key != "cores")
    if not good or not least <= value <= most:
        raise _wrong(key, "out_of_range")
    return value


def _wrong(key: str, reason: str, **more: str) -> HarnessError:
    detail = {"key": key, "reason": reason, **more}
    return HarnessError("room_settings_invalid", detail=detail)


def ceiling(config: paths.HarnessPaths) -> Ceiling:
    """Read `[room]` in host.toml. Without it nothing runs, and every setting has to be there.

    So a file that was cut off, or a name with a slip in it, is a refusal and never a wider limit.
    """
    return _ceiling(config, host.settings(config).get("room"))


def _ceiling(config: paths.HarnessPaths, row: object) -> Ceiling:
    if row is None:
        raise HarnessError("room_not_set")
    if not isinstance(row, dict):
        raise _wrong("room", "not_a_table")
    room = cast(dict[str, Any], row)
    if room.keys() - {*SETTINGS, SHARED, CAN}:
        raise _wrong("unknown_setting", "unknown_setting")
    if type(room.get(SHARED, True)) is not bool:
        raise _wrong(SHARED, "not_true_or_false")
    words: object = room.get(CAN, [])
    if not isinstance(words, list) or not all(
        isinstance(one, str) and WORD.fullmatch(one)
        for one in cast(list[object], words)
    ):
        raise _wrong(CAN, "no_list_of_words")
    for key in SETTINGS:
        if key not in room:
            raise _wrong(key, "missing")
    if room["end"] is not True or [*room][-1] != "end":
        raise _wrong("end", "not_true_or_not_last")
    online, memory = _online(), _memory() / GIB
    space = 1_000_000  # Work may lie on any file system. That one is looked at when a run asks.
    size = Size(
        int(_limit(room, "cores", 1, len(online))),
        int(_limit(room, "memory_gb", 1, memory) * GIB),
        int(_limit(room, "disk_gb", 0, space) * GIB),
    )
    load = _limit(room, "max_load", 1, 1_000_000)
    disk_wait = _limit(room, "max_disk_wait", 1, 100)
    kept = {
        key: 0.0 if (value := _limit(room, key, 0, most)) == math.inf else value
        for key, most in (
            ("keep_free_memory_gb", memory),
            ("keep_free_disk_gb", space),
            ("keep_idle_cores", len(online)),
        )
    }
    if disk_wait != math.inf and not _DISK_WAIT.exists():
        # Never a limit that is set and not looked at.
        raise _wrong("max_disk_wait", "not_measured_by_this_kernel")
    place, only_on = room["pause_file"], room["only_on_cpus"]
    if type(place) is not str or not (
        place == OFF or (place.startswith(("/", "~/")) and place.isprintable())
    ):
        raise _wrong("pause_file", "no_path")
    cpus = online
    if only_on != OFF:
        cpus = cpu_ids(only_on) if type(only_on) is str else frozenset[int]()
        if len(cpus) < size.cores or not cpus <= online:
            raise _wrong("only_on_cpus", "out_of_range")
    # A run of the full size has to be able to start when nobody else is there. Otherwise it would wait for ever.
    for key, other, never in (
        ("memory_gb", "keep_free_memory_gb", room["memory_gb"] + kept["keep_free_memory_gb"] > memory),
        ("cores", "keep_idle_cores", _idle(size.cores, kept["keep_idle_cores"]) > len(cpus)),
        ("cores", "max_load", size.cores + NOISE > load),
    ):  # fmt: skip
        if never:
            raise _wrong(key, "never_met", **{"with": other})
    pause = None
    if place != OFF:
        pause = host.place(config, place)
    return Ceiling(
        size,
        pause,
        max_load=load,
        keep_memory=int(kept["keep_free_memory_gb"] * GIB),
        keep_disk=int(kept["keep_free_disk_gb"] * GIB),
        only_on="" if only_on == OFF else only_on,
        keep_idle=kept["keep_idle_cores"],
        disk_wait=disk_wait,
        shared_sets=room.get(SHARED, True),
        can=frozenset(cast(list[str], words)),
    )


def _idle(cores: int, kept: float) -> float:
    """The processors that a run and an idle reserve need. All of a machine are never idle, so some have to be over."""
    return cores + kept + NOISE if kept else cores


def proposal(config: paths.HarnessPaths) -> str:
    """The lines for a machine that has none. They give a quarter of it."""
    state = config.state
    disk = os.statvfs(next(at for at in (state, *state.parents) if at.exists()))
    given: dict[str, object] = {
        "cores": max(1, len(_online()) // 4),
        "memory_gb": max(1, _memory() // GIB // 4),
        "disk_gb": disk.f_bavail * disk.f_frsize // GIB // 4,
        "pause_file": "~/check-room/pause",
        "end": True,
    }
    rows = [f"{key} = {json.dumps(given.get(key, OFF))}" for key in SETTINGS]
    return "\n".join(["[room]", *rows]) + "\n"


def set_up(config: paths.HarnessPaths) -> None:
    """Write host.toml where there is none. In one that is there somebody may be writing, so nobody adds to it."""
    config.host_toml.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    # Whole or not at all. An empty one would be taken for somebody's own.
    files.atomic_write(config.host_toml, proposal(config).encode(), replace=False)


def paused(config: paths.HarnessPaths) -> bool:
    """Whether another project holds our starts now, for small work that takes no room and still waits for that. Without a
    `[room]` nobody can, and where it can't be read nobody knows."""
    try:
        with _free(ceiling(config).pause) as free:
            return not free
    except HarnessError as error:
        return error.code != "room_not_set"


def look(
    config: paths.HarnessPaths,
    size: Size = LEAST,
    needs: Sequence[str] = (),
    *,
    table: bool = False,
    folder: Path | None = None,
) -> dict[str, Any]:
    """What `harness machines` shows of the machine it runs on. `obstacle` is what is in the way of this size."""
    # Others see it here, also of a machine on which nobody ever begins a session.
    full: dict[str, Any] = {"disk": disk_said.told(config, keep=False), "checks": listener_cost.said(config.state), "t3": listener_cost.pressure(config.state, readers=True)}  # fmt: skip
    if table:
        from harness_core import machine_sample

        full["host"] = machine_sample.report(config)
    try:
        view = Room(config, needs=needs).view(
            size, sample=full.get("host"), folder=folder
        )
        return view | full
    except HarnessError as error:
        if table and error.code in ("room_settings_invalid", "host_settings_invalid"):
            return {
                "unreachable": error.code,
                "obstacle": error.code,
                "room_error": str(error),
            } | full
        if table and error.code == "room_no_manager":
            return {"unreachable": error.code, "obstacle": error.code} | full
        if error.code != "room_not_set":
            raise
        if table:
            from harness_core import machine_fit

            machine_fit.attach(config, full["host"])
        return {"not_set": proposal(config), "obstacle": error.code} | full


def _online() -> frozenset[int]:
    """The processors of this machine by their numbers, which may have gaps."""
    try:
        return cpu_ids(_ONLINE.read_text().strip()) or frozenset(range(_count()))
    except OSError:
        return frozenset(range(_count()))


def _count() -> int:
    return os.cpu_count() or 1


def _memory() -> int:
    return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")


def idle_ticks(stat: str, only: frozenset[int]) -> int:
    """Idle time since boot of these processors, or of all. Waiting for a disk leaves a core free for others."""
    rows = [line.split() for line in stat.splitlines() if line.startswith("cpu")]
    names = {f"cpu{number}" for number in only} or {"cpu"}
    return sum(int(row[4]) + int(row[5]) for row in rows if row[0] in names)


def disk_wait(text: str) -> float:
    """The share of the last minute, in percent, in which somebody waited for a disk."""
    return float(text.split("avg60=", 1)[1].split()[0])


def waits_of_others(whole: float, groups: Path = _GROUPS, units: Sequence[Path] = _UNITS) -> float:  # fmt: skip
    """The share of the last minute in which somebody waited for a disk who isn't a service that says that it can wait. A clean-up has
    `IOSchedulingClass=idle`, and what it waits for is nobody's trouble.

    Several wait at the same moment, so all parts together are more than the whole. The others get their share of it, and never less
    than whoever of them has waited longest."""

    @cache
    def can_wait(name: str) -> bool:
        name = re.sub(r"@.*(?=\.service$)", "@", name)
        there = next((one / name for one in units if (one / name).is_file()), None)
        return bool(there and _CAN_WAIT.search(there.read_text(errors="replace")))

    others, idle = [0.0], 0.0
    for at, inner, names in os.walk(groups):
        if inner or "io.pressure" not in names:
            continue
        try:
            part = disk_wait(Path(at, "io.pressure").read_text())
            services = [one for one in Path(at).parts if one.endswith(".service")]
            if part and any(map(can_wait, services)):
                idle += part
            else:
                others.append(part)
        except OSError, IndexError:
            # It has just ended, or this kernel doesn't count for each one.
            continue
    if not idle:
        return whole
    return min(whole, max(*others, whole * sum(others) / (sum(others) + idle)))


def read_machine(
    folder: Path,
    runs: Sequence[Run],
    cpus: frozenset[int] = frozenset(),
    most_wait: float = math.inf,
) -> Reading:
    """Who waits for the disk is only looked at where it would stop somebody (`most_wait`)."""
    lines = Path("/proc/meminfo").read_text().splitlines()
    available = next(int(x.split()[1]) for x in lines if x.startswith("MemAvailable:"))
    disk = os.statvfs(folder)
    wait = disk_wait(_DISK_WAIT.read_text()) if _DISK_WAIT.exists() else 0.0
    return Reading(
        at=time.monotonic(),
        idle=idle_ticks(Path("/proc/stat").read_text(), cpus)
        / os.sysconf("SC_CLK_TCK"),
        cpus=len(cpus) or os.cpu_count() or 1,
        memory=available * 1024,
        load=os.getloadavg()[0],
        disk=disk.f_bavail * disk.f_frsize,
        disk_total=disk.f_blocks * disk.f_frsize,
        usage={run.unit: run.cpu_ns for run in runs},
        disk_wait=waits_of_others(wait) if wait > most_wait else wait,
    )


def idle_cores(before: Reading, now: Reading) -> float:
    span = now.at - before.at
    return max(0.0, now.idle - before.idle) / span if span > 0 else 0.0


def used_since(
    start: float, looks: Mapping[float, Mapping[str, int]], alive: Collection[str]
) -> float:
    """Processor time in seconds that runs have used since this look and are over by now, as far as it was seen."""
    if start not in looks:
        return 0
    last: dict[str, int] = {}
    for row in (row for at, row in looks.items() if at > start):
        for unit in row.keys() - alive:
            last[unit] = max(row[unit], last.get(unit, 0))
    before = looks[start]
    return sum(max(0, ns - before.get(unit, 0)) for unit, ns in last.items()) / 1e9


def _coming(held: Sequence[Run]) -> int:
    """Memory that runs were promised and don't hold yet. What they hold is missing in every reading already."""
    return sum(max(0, run.size.memory - run.resident) for run in held)


def _unused(held: Sequence[Run], before: Reading, now: Reading) -> float:
    """What was promised but has not yet appeared in the measured CPU usage."""
    span = now.at - before.at
    expected = 0.0
    for run in held:
        used = now.usage.get(run.unit, 0) - before.usage.get(run.unit, 0)
        rate = used / 1e9 / span if run.unit in before.usage else 0.0
        expected += max(0.0, run.size.cores - rate)
    return expected


def obstacle(
    ask: Size,
    limits: Ceiling,
    runs: Sequence[Run],
    before: Reading,
    now: Reading,
    minute: float | None = None,
    cleaning: int = 0,
    anyway: bool = False,
) -> str:
    """Why this run may not start now, or an empty text. All of it is charged in one decision.

    A running job was promised its whole size. What it does not use yet looks free in every
    reading, so it is taken off before anybody else is let in. Of the disk, what it has written
    already is counted twice, which errs on the full side, and so is what it was promised on another
    file system, because two that look different can share their free space. The load and the last
    minute have seen a young run only in part. The last minute comes last, because it may be unknown.

    `anyway` leaves out what only makes a run slower.
    """
    held = [run for run in runs if run.alive]
    if any(run.unknown for run in held):
        return "run_unknown"
    if (
        not anyway
        and sum(run.size.cores for run in held) + ask.cores > limits.size.cores
    ):
        return "cores_taken"
    if sum(run.size.memory for run in held) + ask.memory > limits.size.memory:
        return "memory_taken"
    disk = sum(run.size.disk for run in held) + cleaning + ask.disk
    if disk > limits.size.disk:
        return "disk_taken"
    if now.memory - _coming(held) - ask.memory < limits.keep_memory:
        return "memory_in_use"
    if now.disk is None:
        return "disk_unavailable"
    if now.disk - disk < limits.keep_disk:
        return "disk_in_use"
    if anyway:
        return ""
    unseen = sum(run.size.cores * math.exp(-run.age / 60) for run in held)
    if now.load + unseen + ask.cores > limits.max_load:
        return "load_limit"
    if now.disk_wait > limits.disk_wait:
        return "disk_wait_limit"
    span = now.at - before.at
    if not WINDOW_S <= span <= STALE_S:
        return "measuring"
    expected = _unused(held, before, now)
    if idle_cores(before, now) - expected < min(ask.cores, now.cpus - NOISE):
        return "cores_in_use"
    if limits.keep_idle:
        if minute is None:
            return "minute_unknown"
        unseen = sum(run.size.cores * max(0.0, 1 - run.age / 60) for run in held)
        if minute - unseen < ask.cores + limits.keep_idle:
            return "idle_limit"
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


@contextmanager
def _free(path: Path | None) -> Generator[bool]:
    """Whether no other project holds our starts. The file stays locked until the block is over."""
    if path is None:
        yield True
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    except OSError as error:
        raise _unreadable(path, error) from None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        except OSError as error:
            raise _unreadable(path, error) from None
        yield True
    finally:
        os.close(fd)


def _unreadable(path: Path, error: OSError) -> HarnessError:
    return HarnessError(
        "room_pause_unreadable",
        paths=[path],
        detail={"errno": errno.errorcode.get(error.errno or 0, "E0")},
    )


@dataclass
class Cleanup:
    """A reservation for a private folder. Only the trip knows how to remove the folder."""

    marker: Path | None = None
    defer: bool = False

    def reserve(self, room: Path, run: str, ask: Ask) -> None:
        # Keep the association with the service even after its connection dies.
        (room / "runs" / run / "trip").symlink_to(ask.folder.absolute())
        if not self.defer:
            return
        path = room / f"cleaning-{run}-{ask.size.disk}"
        try:
            path.symlink_to(ask.folder.absolute())
        except OSError as error:
            print(f"harness run: waiting for cleanup ({error})", file=sys.stderr)
        else:
            self.marker = path


class Room:
    def __init__(
        self,
        config: paths.HarnessPaths,
        *,
        services: Services | None = None,
        read: Callable[[Path, Sequence[Run]], Reading] | None = None,
        needs: Sequence[str] = (),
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
        self.needs = frozenset(needs)
        self.unsettled: HarnessError | None = None
        self.settle()

    def settle(self) -> None:
        """Read what this machine gives now. Whoever waits does it again before each decision."""
        services, read = self.given
        tables = host.settings(self.config)
        self.limits = _ceiling(self.config, tables.get("room"))
        self.backing, _ = host.machine_volume(tables)
        self.tools = tables.get("tools", {})
        # Where a run may be: where its caller is kept, and where this machine wants runs. Counted, started and
        # measured on the same processors.
        self.cpus = frozenset(os.sched_getaffinity(0))
        if self.limits.only_on:
            self.cpus &= cpu_ids(self.limits.only_on)
        self.services: Services = services or UserServices(self.folder, self.cpus)
        self.read = read or partial(
            read_machine, cpus=self.cpus, most_wait=self.limits.disk_wait
        )

    def _space(
        self, folder: Path, now: Reading | None = None
    ) -> tuple[int | None, int]:
        """Cap free and total bytes independently. Before the first reading only the total matters."""
        free = now.disk if now is not None else None
        if now is not None and now.disk_total is not None:
            total = now.disk_total
        else:
            disk = os.statvfs(folder)
            total = disk.f_blocks * disk.f_frsize
        if (
            self.backing is None
            or folder.stat().st_dev != self.config.home.stat().st_dev
        ):
            return free, total
        from harness_core import machine_sample

        backing = machine_sample.backing_space(self.backing)
        if backing is None:
            return None, total
        if free is not None:
            free = min(free, backing.f_bavail * backing.f_frsize)
        return free, min(total, backing.f_blocks * backing.f_frsize)

    def _current(self, folder: Path, now: Reading) -> tuple[Reading, int]:
        free, total = self._space(folder, now)
        if free != now.disk or total != now.disk_total:
            now = replace(now, disk=free, disk_total=total)
        return now, total

    def _possible(self, size: Size, folder: Path, *, check_disk: bool = True) -> None:
        """Refuse what this machine could never give. A decision with a fresh reading checks the disk then."""
        if missing := self.needs - self.limits.can:
            raise HarnessError("machine_lacks", detail={"word": min(missing)})
        if not folder.is_dir():
            raise HarnessError("room_no_such_folder", paths=[folder])
        most = self.limits.size
        if (
            size.cores > most.cores
            or size.memory > most.memory
            or size.disk > most.disk
        ):
            raise HarnessError("room_too_large", detail={**most.shown()})
        if _idle(size.cores, self.limits.keep_idle) > len(self.cpus):
            # None at all when the caller and the machine exclude each other.
            why = {"cores": size.cores, "processors": len(self.cpus)}
            raise HarnessError("room_too_few_processors", detail=why)
        if check_disk:
            _, total = self._space(folder)
            self._fits_disk(size, total)

    def _fits_disk(self, size: Size, total: int) -> None:
        if size.disk + self.limits.keep_disk > total:
            why = {"disk_gb": round(total / GIB, 2)}
            raise HarnessError("room_disk_never_enough", detail=why)

    # --- the gate -------------------------------------------------------------------------------------------------

    @contextmanager
    def _gate(self) -> Generator[None]:
        with files.exclusive_lock(self.folder / "gate", timeout_s=6 * START_S):
            yield

    def _earlier(self, now: Reading) -> Reading | None:
        """Only reuse the start of a measurement, never a decision, and only on the very same processors."""
        try:
            boot, cpus, rows = json.loads((self.folder / "sample").read_bytes())
            if cpus != sorted(self.cpus) or boot != _BOOT.read_text():
                return None
            for at, idle, usage in rows:
                if WINDOW_S <= now.at - at <= STALE_S and 0 <= idle <= now.idle:
                    if isinstance(usage, dict):
                        measured = cast(dict[str, int], usage)
                        if all(type(n) is int and n >= 0 for n in measured.values()):
                            return Reading(at, idle, now.cpus, 0, 0, 0, measured)
        except OSError, ValueError, TypeError, OverflowError:
            return None
        return None

    def _remember(self, before: Reading, now: Reading) -> None:
        # The newest is often too young when a caller follows a probe on a nearby machine.
        rows = [(r.at, r.idle, r.usage) for r in (now, before)]
        try:
            data = json.dumps([_BOOT.read_text(), sorted(self.cpus), rows])
            files.atomic_write(self.folder / "sample", data.encode(), durable=False)
        except OSError, HarnessError:
            return  # A caller without this hint simply measures its own window.

    def _minute(
        self,
        now: Reading,
        before: Reading | None = None,
        runs: Sequence[Run] = (),
        *,
        keep: bool = True,
    ) -> float | None:
        """Cores idle on average over the last minute, from what callers have seen. Kept only under the gate.

        What a run used that is over by now counts as idle: its cores are free again, and whoever gets them is charged
        for them. Otherwise a core that one run leaves to the next would count twice for up to a minute.

        Each look is kept for two minutes, so a line that moves need not measure anew. Until one is a minute old, the load of
        the kernel has to do, or nothing is known.
        """
        path, boot = self.folder / "looks", _BOOT.read_text().strip()
        # Callers that are kept to different processors look at different ones.
        mine = ",".join(map(str, sorted(self.cpus)))
        every: dict[str, list[tuple[float, float]]] = {}
        used: dict[float, dict[str, int]] = {}
        try:
            kept = json.loads(path.read_text())
            if kept["boot"] == boot:
                for cpus, seen in kept["looks"].items():
                    looks = [(float(at), float(idle)) for at, idle in seen]
                    every[cpus] = [x for x in looks if 0 <= now.at - x[0] <= 120]
                # An older harness on this machine reads the looks as well, and leaves this out when it writes.
                for at, row in kept.get("used", []):
                    if 0 <= now.at - at <= 120:
                        used[float(at)] = {
                            str(unit): int(ns) for unit, ns in row.items()
                        }
        except OSError, ValueError, LookupError, TypeError, AttributeError:
            every, used = {}, {}
        looks = every.setdefault(mine, [])
        # The manager forgets a run that has ended well. Whoever saw it a moment ago says for the last time what it used.
        recent = before is not None and 0 <= now.at - before.at <= STALE_S
        seen = {**(before.usage if before and recent else {}), **now.usage}
        alive = {run.unit for run in runs if run.alive}
        known = used.get(looks[-1][0], {}) if looks else {}
        ended = any(
            ns > known.get(unit, 0) for unit, ns in seen.items() if unit not in alive
        )
        if keep and (not looks or now.at - looks[-1][0] >= 5 or ended):
            looks.append((now.at, now.idle))
            used[now.at] = seen
            row = {"boot": boot, "looks": {k: v for k, v in every.items() if v}}
            files.atomic_write(
                path, json.dumps(row | {"used": [*used.items()]}).encode()
            )
        old = [look for look in looks if now.at - look[0] >= 60]
        if not old:
            # The kernel's own minute. It also counts who waits for a disk, so it says too few cores rather than too many.
            # It knows nothing of some processors alone. There the first run after a quiet time waits until there is a minute.
            every_one = len(self.cpus) == len(_online())
            return max(0.0, now.cpus - now.load) if every_one else None
        start, idle = old[-1]
        # Where some are kept to other processors, nobody knows on which ones a run was that is over.
        alone = sum(map(bool, every.values())) == 1
        free = now.idle - idle + (used_since(start, used, alive) if alone else 0)
        return min(free / (now.at - start), now.cpus)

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
            try:
                path.unlink(missing_ok=True)
            finally:
                os.close(fd)  # Whoever looks next clears a place that nobody holds.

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

    def cleaning(self, runs: Sequence[Run]) -> dict[str, tuple[int, str]]:
        """Count the disk once, even when a service ends during the reading. Never delete through a marker."""
        active = {run.name for run in runs if run.alive}
        found: dict[str, tuple[int, str]] = {}
        for name in os.listdir(self.folder):
            match = _CLEANING.fullmatch(name)
            if not match or match[1] in active:
                continue
            marker = self.folder / name
            path = marker
            try:
                path = marker.readlink()
                try:
                    path.lstat()
                except FileNotFoundError:
                    marker.unlink(missing_ok=True)
                    continue
                if not unheld(path):
                    found[match[1]] = int(match[2]), "pending"
                    continue
            except OSError as error:
                if path == marker and isinstance(error, FileNotFoundError):
                    continue
            # Files left behind already count against measured free space.
            found[match[1]] = 0, f"left behind: {path}"
        return found

    def run(
        self,
        ask: Ask,
        *,
        stop: Stop | None = None,
        tell: Callable[[str], None] = lambda _reason: None,
        begun: Callable[[], None] = lambda: None,
        cleanup: Cleanup | None = None,
    ) -> Outcome:
        """Wait for a place, then run. `begun` is called right after the one moment."""
        outside()
        work, argv = ask.work, ask.work.command.argv
        if not argv or not all(argv[:1]) or any("\0" in word for word in argv):
            raise HarnessError("room_command_invalid")
        if not _LABEL.fullmatch(ask.label):
            raise HarnessError("room_label_invalid")
        if not (math.isfinite(work.longest) and work.limit > 0 and ask.wait >= 0):
            raise HarnessError("room_time_invalid")
        self._possible(ask.size, ask.folder)
        stop, asked = stop or Stop(), time.monotonic()
        held: list[Started] = []
        try:
            never = self._line(ask, stop, tell, held)
        except Exception:
            if not held:
                raise
            # The moment has passed. A place or a lock that could not be given back is cleared by the next caller.
            never = None
        if never is not None:
            return never
        waited = elapsed(asked)
        if not held[0].refused:
            try:
                if cleanup is not None:
                    cleanup.reserve(self.folder, held[0].name, ask)
                begun()
            except Exception:
                stop.set()  # Nobody is there any more to whom it matters.
        return follow(self.services, self.runs, held[0], stop, waited=waited)

    def _line(
        self, ask: Ask, stop: Stop, tell: Callable[[str], None], held: list[Started]
    ) -> Outcome | None:
        """Wait in line until a service of ours is in `held`, or say why there is none.

        The first look is taken on joining the line, so the front need not start by measuring, and without a manager this refuses
        at once. All in line hear what is in the way, and only the first one starts, or one that asks for it `anyway`. When the
        patience has ended one look may still be finished, but not one after another.
        """
        first = self.read(ask.folder, self.services.runs())
        before = self._earlier(first) or first
        asked, late = time.monotonic(), False
        with self._ticket(ask.purpose) as ticket:
            while True:
                if stop.is_set():
                    return nothing("cancelled", "before_the_command", elapsed(asked))
                with self._gate():
                    ahead = None if ask.anyway else self._ahead(ticket)
                    may = held if ahead is None else None
                    reason, before = self._decide(before, ask, stop, may)
                if held:
                    return None
                if stop.is_set():
                    continue
                if ahead is not None:
                    tell("in_line")
                    reason = "in_line" if reason in ("", "measuring") else reason
                left = asked + ask.wait - time.monotonic()
                if left <= 0 and (reason != "measuring" or late):
                    if self.unsettled is not None:
                        raise self.unsettled
                    return nothing("no_room", reason, elapsed(asked))
                late = left <= 0
                tell(reason)
                if ahead is not None:
                    _until_gone(ahead, left, stop)
                else:
                    stop.wait(WINDOW_S if reason == "measuring" else min(1.0, left))

    def _decide(
        self, before: Reading, ask: Ask, stop: Stop, held: list[Started] | None
    ) -> tuple[str, Reading]:
        """What is in the way of a start, under the gate: with what this machine says now, not when somebody began to wait.

        With nothing in the way the first in line starts, and is in `held`. Nobody else has that list. Settings that somebody is just
        writing are a refusal only when the patience ends, and a first look at other processors is taken again.
        """
        cpus, self.unsettled = self.cpus, None
        try:
            self.settle()
        except HarnessError as error:
            self.unsettled = error
            return "settings_invalid", before
        with _free(self.limits.pause) as free:
            self._possible(ask.size, ask.folder, check_disk=not free)
            if not free and not ask.anyway:
                return "paused", before
            runs = self.services.runs()
            now = self.read(ask.folder, runs)
            if self.cpus != cpus:
                return "measuring", now
            minute = self._minute(now, before, runs) if self.limits.keep_idle else None
            disk = sum(size for size, _ in self.cleaning(runs).values())
            try:
                now, total = self._current(ask.folder, now)
            except HarnessError as error:
                self.unsettled = error
                return "settings_invalid", before
            self._fits_disk(ask.size, total)
            reason = obstacle(
                ask.size, self.limits, runs, before, now, minute, disk, ask.anyway
            )
            if now.at - before.at >= WINDOW_S:
                before = now
            if reason == "run_unknown":
                self.unsettled = unknown(next(run for run in runs if run.unknown))
            if not reason and held is not None and not stop.is_set():
                sweep(self.services, self.runs, runs)
                held.append(begin(self.services, self.runs, ask, stop))
            return reason, before

    def _estimate(
        self,
        sample: dict[str, Any],
        held: Sequence[Run],
        before: Reading,
        now: Reading,
        minute: float | None,
        reason: str,
    ) -> None:
        """Use this look's manager data. Do not ask it again or reserve anything."""
        from harness_core import machine_fit

        if (
            any(run.unknown for run in held)
            or not WINDOW_S <= now.at - before.at <= STALE_S
        ):
            return
        limits = self.limits
        promised = _unused(held, before, now)
        memory = limits.keep_memory + _coming(held)
        available = min(
            limits.size.cores - sum(run.size.cores for run in held),
            idle_cores(before, now) - promised,
            limits.max_load
            - now.load
            - sum(run.size.cores * math.exp(-run.age / 60) for run in held),
        )
        if limits.keep_idle and minute is not None:
            unseen = sum(run.size.cores * max(0.0, 1 - run.age / 60) for run in held)
            available = min(available, minute - unseen - limits.keep_idle)
        machine_fit.attach(
            self.config,
            sample,
            promised=promised + limits.keep_idle,
            reserved=memory,
            run_cores=None
            if reason == "minute_unknown"
            else 0
            if reason
            else max(0.0, available),
            run_bytes=max(
                0,
                min(
                    now.memory - memory,
                    limits.size.memory - sum(run.size.memory for run in held),
                ),
            ),
        )

    def view(
        self,
        size: Size = LEAST,
        *,
        hint: bool = False,
        sample: dict[str, Any] | None = None,
        folder: Path | None = None,
    ) -> dict[str, Any]:
        """Measure the job's filesystem when known. The queue and cleanup markers always live in the room."""
        folder = self.folder if folder is None else folder
        runs = self.services.runs()
        now = self.read(folder, runs)
        before = self._earlier(now)
        if before is None:
            before = now
            time.sleep(WINDOW_S)
            now = self.read(folder, runs)
        self._remember(before, now)
        held = [run for run in runs if run.alive]
        waiting = sorted(
            (match[1], name)
            for name in os.listdir(self.folder / "waiting")
            if (match := _TICKET.fullmatch(name))
            and not unheld(self.folder / "waiting" / name)
        )
        with _free(self.limits.pause) as free:
            paused = not free
        known = {run.name for run in held}
        first = "paused" if paused else "in_line" if waiting else ""
        now, total = self._current(folder, now)
        try:
            self._possible(size, folder, check_disk=False)
            self._fits_disk(size, total)
        except HarnessError as error:
            first = error.code
        minute = self._minute(now, before, runs, keep=False)
        cleaning = self.cleaning(runs)
        reserved = sum(amount for amount, _ in cleaning.values())
        reason = first or obstacle(
            size, self.limits, runs, before, now, minute, reserved
        )
        if sample:
            self._estimate(sample, held, before, now, minute, reason)
        if hint:
            # A hint ranks machines for any size. Only _decide can grant a place, with the actual tools and filesystem.
            ceiling = self.limits.size
            cores = ceiling.cores - sum(run.size.cores for run in held)
            memory = min(
                ceiling.memory - sum(run.size.memory for run in held),
                now.memory - self.limits.keep_memory - _coming(held),
            )
            disk = 0
            if now.disk is not None:
                disk = min(ceiling.disk, now.disk - self.limits.keep_disk)
                disk -= sum(run.size.disk for run in held) + reserved
            names = self.tools
            return {
                "obstacle": reason,
                "ceiling": [ceiling.cores, ceiling.memory, ceiling.disk],
                "disk_limit": total - self.limits.keep_disk,
                "free": [
                    min(cores, idle_cores(before, now)),
                    memory,
                    disk,
                ],
                "idle": round(min(1.0, idle_cores(before, now) / now.cpus), 2),
                "can": sorted(self.limits.can),
                "tools": sorted(cast(dict[str, Any], names))
                if isinstance(names, dict)
                else [],
            }
        blocked = [way_out(unknown(run)) for run in held if run.unknown]
        held = [run for run in held if not run.unknown]
        return {
            "blocked": blocked,
            "obstacle": reason,
            "ceiling": self.limits.size.shown(),
            "only_on_cpus": self.limits.only_on,
            "against_sessions": against_sessions(USER_SLICE),
            "taken": {
                "cores": sum(run.size.cores for run in held),
                "memory_gb": round(sum(run.size.memory for run in held) / GIB, 2),
                "disk_gb": round(
                    (sum(run.size.disk for run in held) + reserved) / GIB, 2
                ),
            },
            "cleanup": {name: state for name, (_, state) in cleaning.items()},
            "machine": {
                "cores": now.cpus,
                "idle_cores": round(idle_cores(before, now), 1),
                "load": round(now.load, 1),
                "memory_free_gb": round(now.memory / GIB, 1),
                "disk_free_gb": None if now.disk is None else round(now.disk / GIB, 1),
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


def _until_gone(path: Path, left: float, stop: Stop) -> None:
    """Watch one caller, not the line. Whoever wakes decides again from the start."""
    until = time.monotonic() + left
    while time.monotonic() < until and not stop.wait(0.25):
        if unheld(path):
            return
