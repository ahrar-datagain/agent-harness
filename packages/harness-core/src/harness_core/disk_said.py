"""The one line about the disk that anybody hears: at the start of a session, in a brief, and from another machine.

It travels with a trip to another machine (`trip.CODE`), so it needs nothing beside it but what travels too."""

import time
from collections.abc import Callable, Mapping
from contextlib import suppress
from datetime import datetime
from typing import Any, Final

from harness_core import disk, disk_cleaners, paths
from harness_core.errors import HarnessError, render
from harness_core.user_timer import Timer, folder

__all__ = ["HOURLY", "alarm", "looked", "told"]

_ERRORS: Final = (OSError, HarnessError, ValueError, KeyError, TypeError)
HOURLY: Final = Timer(
    "disk", "# Written by `harness disk hourly`. A change here is overwritten."
)


def looked(said: Mapping[str, Any], now: float) -> float:
    """When the disk was looked at last. Before the first look: since when somebody could have, which is since the timer was
    set up, or without one since the first reading that is kept."""
    if said["looks"]:
        return said["looks"][-1]["at"]
    present = HOURLY.present()
    kept = min((row[0] for row in said["free"]), default=now)
    return max(((folder() / name).stat().st_mtime for name in present), default=kept)


def alarm(config: paths.HarnessPaths, now: float) -> str:
    """Why the disk is too full now, for the other machines, or nothing. It never fails, and leaves nothing behind."""
    said: dict[str, Any] = {"free": [], "looks": []}
    with suppress(*_ERRORS):
        said = disk.read(config)
    with suppress(*_ERRORS):
        return disk.alarm(config, said, now)
    return ""


def told(
    config: paths.HarnessPaths, now: float | None = None, *, keep: bool = True
) -> str:
    """What somebody has to know, or nothing if all is well. It never fails: whoever asks has come for something else.
    Without `keep` it leaves nothing behind."""
    now = time.time() if now is None else now
    wrong: list[str] = []

    def ask[T](what: Callable[[], T], nothing: T) -> T:
        # Each by itself: a file that nobody can read hides nothing that the others have to say.
        try:
            return what()
        except _ERRORS as exc:
            wrong.append(f"Not all of it can be read: {render(exc)}.")
            return nothing

    nothing: dict[str, Any] = {"free": [], "looks": []}
    said = ask(lambda: disk.read(config), nothing)
    found = [ask(lambda: disk.line(config, said, now, keep=keep), "")]
    if idle := ask(lambda: disk_cleaners.trouble(config, now), []):
        more = f" and {len(idle) - 1} more like it" if len(idle) > 1 else ""
        found.append(f"A clean-up needs somebody: {idle[0]}{more}.")
    found.append(ask(lambda: _late(said, now), ""))
    text = " ".join(filter(None, [*found, *wrong]))
    return f"Disk: {text}" if text else ""


def _late(said: Mapping[str, Any], now: float) -> str:
    """A timer that has stopped looks just like a disk on which nothing happens. So that is said too."""
    since = looked(said, now)
    if now - since <= disk.LATE_S or not HOURLY.present():
        return ""
    return (
        f"The look every night has not come since {datetime.fromtimestamp(since):%-d %b}. "
        "`harness disk hourly` says how its timer stands."
    )
