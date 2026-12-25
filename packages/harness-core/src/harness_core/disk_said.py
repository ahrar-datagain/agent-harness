"""The one line about the disk that anybody hears: at the start of a session, in a brief, and from another machine.

It travels with a trip to another machine (`trip.CODE`), so it needs nothing beside it but what travels too."""

import time
from contextlib import suppress
from datetime import datetime
from typing import Final

from harness_core import disk, disk_cleaners, paths
from harness_core.errors import HarnessError, render
from harness_core.user_timer import Timer, folder

__all__ = ["HOURLY", "alarm", "looked", "told"]

HOURLY: Final = Timer(
    "disk", "# Written by `harness disk hourly`. A change here is overwritten."
)


def looked(said: dict[str, list[dict[str, float]]]) -> float:
    """When the disk was looked at last, or since when the timer has been there to do it. Zero where neither is."""
    if said["looks"]:
        return said["looks"][-1]["at"]
    present = HOURLY.present()
    return max(((folder() / name).stat().st_mtime for name in present), default=0.0)


def alarm(config: paths.HarnessPaths, now: float) -> str:
    """Why the disk is too full now, for the other machines, or nothing. It never fails, and leaves nothing behind."""
    with suppress(OSError, HarnessError, ValueError, KeyError, TypeError):
        return disk.alarm(config, disk.read(config), now)
    return ""


def told(
    config: paths.HarnessPaths, now: float | None = None, *, keep: bool = True
) -> str:
    """What somebody has to know, or nothing if all is well. It never fails: whoever asks has come for something else.
    Without `keep` it leaves nothing behind."""
    now = time.time() if now is None else now
    try:
        said = disk.read(config)
        text = disk.line(config, said, now, keep=keep)
        if idle := disk_cleaners.trouble(config, now):
            more = f" and {len(idle) - 1} more like it" if len(idle) > 1 else ""
            text = f"{text or 'Disk:'} A clean-up needs somebody: {idle[0]}{more}."
        if text:
            return text
        # A timer that has stopped looks just like a disk on which nothing happens. So that is said too.
        since = looked(said)
        if since and now - since > disk.LATE_S and HOURLY.present():
            return (
                f"Disk: the look every night has not come since {datetime.fromtimestamp(since):%-d %b}. "
                "`harness disk hourly` says how its timer stands."
            )
    except (OSError, HarnessError, ValueError, KeyError, TypeError) as exc:
        return f"Disk warning · {render(exc)}"
    return ""
