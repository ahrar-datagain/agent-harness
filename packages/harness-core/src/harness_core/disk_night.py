"""The hourly run that keeps the free space of this machine. It clears the temporary folder each time, and once a night it
looks at the whole disk."""

import shlex
import time
from collections.abc import Callable
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from typing import Any, Final, Literal

from harness_core import disk, disk_clean, disk_look, paths, room, ways_try
from harness_core.disk_said import HOURLY, looked
from harness_core.errors import HarnessError
from harness_core.installation import runs_from_installed
from harness_core.user_timer import environment, folder, quoted

__all__ = ["apply", "due", "hourly", "remove", "shown", "timer", "units"]

NIGHT: Final = range(1, 6)
"""The hours of this machine in which the look belongs."""
_AGAIN_S: Final = 20 * disk.HOUR


def due(since: float, now: float) -> bool:
    """At night if the last look is of another night. By day only if it is missing for days, because the machine is off at
    night: people have releases by day, and not every disk lets a quiet reader wait. `since` is `disk_said.looked`, so the
    first look waits for the night too. If that is still to come, the clock was wrong once, and the night is early enough."""
    age = now - since
    night = datetime.fromtimestamp(now).hour in NIGHT
    return age > disk.LATE_S or night and not 0 <= age <= _AGAIN_S


def hourly(
    config: paths.HarnessPaths, now: Callable[[], float] = time.time
) -> dict[str, Any] | None:
    """What the timer starts. It returns the look, if it was time for one. On a disk that is quite full nothing can be kept, and
    the clean-up has to come all the same. It comes first, so that the look sees the disk as it is afterwards: where tests are
    stopped by their time limit, a day leaves a hundred folders. If somebody looks by hand at this moment, that is as good."""
    said = disk.read(config)
    with suppress(OSError, HarnessError):
        said = disk.note(config, now())
    if room.paused(config):
        return None
    from harness_core import ways_pictures

    disk_clean.hourly(config, True, now)
    ways_pictures.expire(config, now())
    with suppress(OSError, HarnessError):
        ways_try.clear(config)
    first = not said["looks"] and datetime.fromtimestamp(now()).hour in NIGHT
    if not (first or due(looked(said, now()), now())):
        return None
    try:
        return disk_look.look(config, now=now)
    except HarnessError as exc:
        if exc.code != "disk_look_at_work":
            raise
        return None


def units() -> dict[str, str]:
    """The timer and its service. They call the installed program, so an update needs no new files."""
    harness = paths.resolve().home / ".local/bin/harness"
    limit = (disk_look.LIMIT_S + disk_clean.LIMIT_S) // 60 + 10
    service = (
        f"{HOURLY.mark}\n[Unit]\nDescription=Harness: how full the disk is\n\n"
        f"[Service]\nType=oneshot\nExecStart={quoted(str(harness))} disk hourly --now\n"
        # bfq and mq-deadline honour idle I/O. A disk with [none] ignores it: https://docs.kernel.org/block/ioprio.html
        f"{environment()}Nice=19\nIOSchedulingClass=idle\nCPUWeight=1\nMemoryMax=2G\n"
        f"TimeoutStartSec={limit}min\n"
    )
    timer = (
        f"{HOURLY.mark}\n[Unit]\nDescription=Harness: how full the disk is, every hour\n\n"
        "[Timer]\nOnCalendar=hourly\nRandomizedDelaySec=5min\nPersistent=true\n\n"
        "[Install]\nWantedBy=timers.target\n"
    )
    return {HOURLY.service: service, HOURLY.timer: timer}


def timer() -> Literal["none", "old", "elsewhere", "off", "ok"]:
    return HOURLY.state(units())


def apply() -> None:
    """Write the timer and switch it on. Again changes nothing."""
    if not runs_from_installed(paths.resolve(), Path(__file__)):
        raise HarnessError("disk_not_installed")
    HOURLY.apply(units())


def remove(config: paths.HarnessPaths) -> bool:
    """Whoever switches it off doesn't miss what it did."""
    there = HOURLY.remove()
    disk_clean.hourly(config, wanted=False)
    return there


def shown() -> str:
    return "\n".join(
        f"# {shlex.quote(str(folder() / name))}\n{text}"
        for name, text in units().items()
    )
