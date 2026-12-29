"""The nightly run for the four numbers: sort the day's answers, count the days that are over, and look whether something got worse."""

from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path
from typing import Final, Literal

from harness_core import paths
from harness_core.bench import collect, labels
from harness_core.errors import HarnessError
from harness_core.installation import runs_from_installed
from harness_core.numbers import alarm, days
from harness_core.user_timer import Timer, environment, quoted, systemctl

_NIGHTLY: Final = Timer("numbers", "# Written by the harness. A change here is overwritten.")  # fmt: skip


def units() -> dict[str, str]:
    """The timer and its service. They call the installed program, so an update needs no new files. A day is one of UTC on all
    machines. The second time sees what the others have counted, and what had no room before."""
    harness = paths.resolve().home / ".local/bin/harness"
    service = (
        f"{_NIGHTLY.mark}\n[Unit]\nDescription=Harness: count what each project got from the day\nAfter=harness-history.service\n"
        "# A held machine ends the run with 75: again after 20 minutes, three times.\n"
        "StartLimitIntervalSec=2h\nStartLimitBurst=4\n\n[Service]\nType=oneshot\n"
        f"ExecStart={quoted(str(harness))} numbers count --gives-way\n{environment()}"
        # Only the schedulers bfq and mq-deadline support it, a disk with [none] doesn't: https://docs.kernel.org/block/ioprio.html
        "Nice=19\nIOSchedulingClass=idle\nCPUWeight=1\nMemoryMax=4G\nTimeoutStartSec=2h\n"
        "Restart=on-failure\nRestartSec=20min\nRestartPreventExitStatus=1 2\n"
    )
    timer = (
        f"{_NIGHTLY.mark}\n[Unit]\nDescription=Harness: count what each project got from the day, every night\n\n"
        "[Timer]\nOnCalendar=*-*-* 00:20:00 UTC\nOnCalendar=*-*-* 03:20:00 UTC\nPersistent=true\n\n"
        "[Install]\nWantedBy=timers.target\n"
    )
    return {_NIGHTLY.service: service, _NIGHTLY.timer: timer}


def timer() -> Literal["none", "old", "elsewhere", "off", "ok"]:
    return _NIGHTLY.state(units())


def apply() -> None:
    """Write the timer and switch it on. Again changes nothing. If this version counts by another rule than the last night did, it counts anew
    now, behind everybody else: until then nothing could be compared."""
    config = paths.resolve()
    if not runs_from_installed(config, Path(__file__)):
        raise HarnessError("numbers_not_installed")
    _NIGHTLY.apply(units())
    if (last := days.own(config.state)) and last.get("rule", 1) != days.RULE:
        systemctl("start", "--no-block", _NIGHTLY.service)


def run(config: paths.HarnessPaths) -> tuple[list[str], list[str], bool]:
    """What was done, what didn't work, and whether the days were counted. Without new answers, or without a model that sorts them, the
    rest is counted all the same."""
    said, trouble, good = list[str](), list[str](), [False]

    def answers() -> None:
        found = labels.label(config.state)
        said.append(f"{sum(found.done.values())} answers sorted, {found.tokens:,} tokens.")  # fmt: skip
        if found.left:
            trouble.append(f"{found.left} answers have to wait: {found.why}")

    def counted() -> None:
        row, more = days.count(config, time.time())
        said.append(f"{len(row['projects'])} projects and {len(row['repos'])} repositories counted up to {row['until']}.")  # fmt: skip
        trouble.extend(more)
        good[0] = True

    def rung() -> None:
        found = alarm.look(config, time.time())
        said.append(f"Worse than before on two days: {len(found)}.")

    steps: dict[str, Callable[[], object]] = {
        "new answers": lambda: collect.collect(config.state),
        "sorting them": answers,
        "counting": counted,
        "looking for what got worse": rung,
    }
    for name, step in steps.items():
        try:
            step()
        except (HarnessError, OSError, ValueError, KeyError) as exc:
            trouble.append(f"{name}: {exc.code if isinstance(exc, HarnessError) else exc!r}")  # fmt: skip
    return said, trouble, good[0]
