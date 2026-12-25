"""The hourly run that keeps the free space of this machine, and looks at the whole disk once a night."""

import shlex
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any, Final, Literal

from harness_core import disk, disk_cleaners, disk_look, paths
from harness_core.errors import HarnessError, render
from harness_core.installation import runs_from_installed
from harness_core.user_timer import Timer, environment, folder, quoted

__all__ = ["apply", "due", "hourly", "remove", "shown", "timer", "told", "units"]

NIGHT: Final = range(1, 6)
"""The hours of this machine in which the look belongs."""
_AGAIN_S: Final = 20 * disk.HOUR
_HOURLY: Final = Timer(
    "disk", "# Written by `harness disk hourly`. A change here is overwritten."
)


def due(said: dict[str, Any], now: float) -> bool:
    """At night if the last look is of another night. By day only if it is missing for days, because the machine is off at
    night: people have releases by day, and not every disk lets a quiet reader wait."""
    since = now - said["looks"][-1]["at"] if said["looks"] else float("inf")
    if since < 0 or since > disk.LATE_S:
        return True
    return since > _AGAIN_S and datetime.fromtimestamp(now).hour in NIGHT


def hourly(
    config: paths.HarnessPaths, now: Callable[[], float] = time.time
) -> dict[str, Any] | None:
    """What the timer starts. It returns the look, if it was time for one."""
    said = disk.note(config, now())
    if not due(said, now()) or disk.paused(config):
        return None
    return disk_look.look(config, now=now)


def told(config: paths.HarnessPaths, now: float) -> str:
    """What somebody here has to know of the disk, in one line. Nothing if all is well. It never fails: whoever asks has
    come for something else."""
    try:
        text = disk.line(config, now)
        if idle := disk_cleaners.trouble(config, now):
            more = f" and {len(idle) - 1} more like it" if len(idle) > 1 else ""
            text = f"{text or 'Disk:'} A clean-up needs somebody: {idle[0]}{more}."
        if text:
            return text
        looks = disk.read(config)["looks"]
        # A timer that has stopped looks just like a disk on which nothing happens. So that is said too.
        if _HOURLY.present() and looks and now - looks[-1]["at"] > disk.LATE_S:
            when = datetime.fromtimestamp(looks[-1]["at"])
            return (
                f"Disk: the look every night has not come since {when:%-d %b}. "
                "`harness disk hourly` says how its timer stands."
            )
    except disk.ERRORS as exc:
        return f"Disk warning · {render(exc)}"
    return ""


def units() -> dict[str, str]:
    """The timer and its service. They call the installed program, so an update needs no new files."""
    harness = paths.resolve().home / ".local/bin/harness"
    limit = disk_look.LIMIT_S // 60 + 10
    service = (
        f"{_HOURLY.mark}\n[Unit]\nDescription=Harness: how full the disk is\n\n"
        f"[Service]\nType=oneshot\nExecStart={quoted(str(harness))} disk hourly --now\n"
        f"{environment()}Nice=19\nIOSchedulingClass=idle\nCPUWeight=1\nMemoryMax=2G\n"
        f"TimeoutStartSec={limit}min\n"
    )
    timer = (
        f"{_HOURLY.mark}\n[Unit]\nDescription=Harness: how full the disk is, every hour\n\n"
        "[Timer]\nOnCalendar=hourly\nRandomizedDelaySec=5min\nPersistent=true\n\n"
        "[Install]\nWantedBy=timers.target\n"
    )
    return {_HOURLY.service: service, _HOURLY.timer: timer}


def timer() -> Literal["none", "old", "elsewhere", "off", "ok"]:
    return _HOURLY.state(units())


def apply() -> None:
    """Write the timer and switch it on. Again changes nothing."""
    if not runs_from_installed(paths.resolve(), Path(__file__)):
        raise HarnessError("disk_not_installed")
    _HOURLY.apply(units())


def remove() -> bool:
    return _HOURLY.remove()


def shown() -> str:
    return "\n".join(
        f"# {shlex.quote(str(folder() / name))}\n{text}"
        for name, text in units().items()
    )
