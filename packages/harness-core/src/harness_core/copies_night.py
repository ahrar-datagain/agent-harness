"""The nightly run that keeps the copy of this machine's unfinished work up to date, after the daily text is written."""

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Final, Literal

from harness_core import copies, copies_text, history_state, paths
from harness_core.errors import HarnessError
from harness_core.installation import runs_from_installed
from harness_core.user_timer import Timer, environment, quoted

__all__ = ["apply", "failed", "last", "timer", "units"]

_NIGHTLY: Final = Timer(
    "copies", "# Written by the harness. A change here is overwritten."
)
_AFTER: Final = timedelta(minutes=5)
"""So long after the daily text begins. systemd then lets this one wait until that one has ended."""


def failed(state: dict[str, Any]) -> bool:
    """Whether a run has copied nothing at all, for example because the disk is full. One project that can't be read is in the
    list, and the others are in the copy."""
    tried = state["repos"].values()
    return bool(tried) and all(one["trouble"] for one in tried)


def units() -> dict[str, str]:
    """The timer and its service. They call the installed program, so an update needs no new files. The run may take six hours,
    because a first one that is cut off begins again from nothing, and it reads some gigabytes for most of an hour. It isn't
    tried again after 1, when nothing was copied, or 2, a wrong command: neither gets better by itself. Idle work on the disk
    counts only with the schedulers bfq and mq-deadline."""
    config, chosen = paths.resolve(), history_state.settings()
    harness = config.home / ".local/bin/harness"
    at = datetime.combine(datetime.min, chosen.nightly) + _AFTER
    service = (
        f"{_NIGHTLY.mark}\n[Unit]\nDescription=Harness: copy the unfinished work\nAfter=harness-history.service\n"
        "# A held machine ends the run with 75: again after 20 minutes, three times.\n"
        "StartLimitIntervalSec=12h\nStartLimitBurst=4\n\n[Service]\nType=oneshot\n"
        f"ExecStart={quoted(str(harness))} copies write --gives-way\n{environment()}"
        "Nice=19\nIOSchedulingClass=idle\nCPUWeight=1\nMemoryMax=4G\n"
        "TimeoutStartSec=6h\n"
        "Restart=on-failure\nRestartSec=20min\nRestartPreventExitStatus=1 2\n"
    )
    timer = (
        f"{_NIGHTLY.mark}\n[Unit]\nDescription=Harness: copy the unfinished work every night\n\n"
        f"[Timer]\nOnCalendar=*-*-* {at:%H:%M}:00 {chosen.zone.key}\nPersistent=true\n\n"
        "[Install]\nWantedBy=timers.target\n"
    )
    return {_NIGHTLY.service: service, _NIGHTLY.timer: timer}


def timer() -> Literal["none", "old", "elsewhere", "off", "ok"]:
    return _NIGHTLY.state(units())


def apply() -> None:
    """Write the timer and switch it on. Again changes nothing."""
    if not runs_from_installed(paths.resolve(), Path(__file__)):
        raise HarnessError("copies_not_installed")
    _NIGHTLY.apply(units())


def last(config: paths.HarnessPaths) -> str:
    """The first two lines of the list: of when the copy is, and whether somebody has to look at something. Empty without one."""
    try:
        with (copies.folder(config) / copies_text.LIST).open() as text:
            when, what = text.readline().strip(), text.readline().strip()
    except OSError, ValueError:
        return ""
    return f"{when}. {what}" if when and what else ""
