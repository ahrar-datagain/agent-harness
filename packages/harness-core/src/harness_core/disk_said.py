"""The one line about the disk that anybody hears: at the start of a session, in a brief, and from another machine.

It travels with a trip to another machine (`trip.CODE`), so it needs nothing beside it but what travels too."""

import json
import time
from collections.abc import Callable, Mapping
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from typing import Any, Final, cast

from harness_core import disk, disk_cleaners, files, paths
from harness_core.errors import HarnessError, render
from harness_core.user_timer import Timer, folder

__all__ = ["HOURLY", "alarm", "heard", "looked", "told"]

_ERRORS: Final = (OSError, HarnessError, ValueError, KeyError, TypeError)
TOLD_S: Final = disk.DAY
"""So long it is enough that a session of this machine was told."""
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


def _full(config: paths.HarnessPaths, now: float) -> dict[str, str]:
    said: dict[str, Any] = {"free": [], "looks": []}
    with suppress(*_ERRORS):
        said = disk.read(config)
    with suppress(*_ERRORS):
        return disk.alarm(config, said, now)
    return {}


def alarm(config: paths.HarnessPaths, now: float, *, alone: bool = False) -> str:
    """Why a disk is too full now, for the other machines, if no session here has been told so for a day. If this machine
    is `alone`, because T3 no longer runs, whoever was told may be gone with it. Then it always says so. It never fails."""
    full = _full(config, now)
    known: Mapping[str, float] = {} if alone else _known(config, now, full)
    return " ".join(why for name, why in full.items() if name not in known)


def _told_file(config: paths.HarnessPaths) -> Path:
    return disk.folder(config) / "told.json"


def _known(
    config: paths.HarnessPaths, now: float, full: Mapping[str, str]
) -> Mapping[str, float]:
    """The full disks of which a session here was told. One that has room again is forgotten, so that it is news when it fills
    up once more. If nobody can say, nobody was told: to hear it twice does no harm."""
    file = _told_file(config)
    with suppress(*_ERRORS):
        # In a broken note there may be anything.
        said = dict[str, float](cast(Any, files.read_state(file)))
        known = {name: at for name, at in said.items() if name in full and at <= now}
        if known != said:
            files.atomic_write(file, json.dumps(known).encode(), durable=False)
        return {name: at for name, at in known.items() if now - at < TOLD_S}
    return {}


def heard(config: paths.HarnessPaths, text: str, now: float | None = None) -> None:
    """A session is just being shown this text, which `told` gave. If it asks for its user, the other machines need not say
    the same for a day. Called last, because whoever is cut off before has shown nothing."""
    if disk.ASKS not in text:
        return
    now = time.time() if now is None else now
    # On a disk without any room it can't be written down. Then the others say it as well, which is right on such a day.
    with suppress(*_ERRORS):
        files.ensure_private_dir(disk.folder(config))
        said = dict.fromkeys(_full(config, now), now)
        file = _told_file(config)
        files.atomic_write(file, json.dumps(said).encode(), durable=False)


def told(
    config: paths.HarnessPaths, now: float | None = None, *, keep: bool = True
) -> str:
    """What somebody has to know, or nothing if all is well. It never fails: whoever asks has come for something else.
    Without `keep` it leaves nothing behind. Whoever shows it to a session says so with `heard`."""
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
