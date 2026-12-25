"""How full the disk of this machine is, when it will be too full at this rate, and who has to hear of it.

Too full is not zero. It is the floor below which the machine cannot do what it needs next: T3 copies its whole database
before each update, and heavy runs keep a reserve of their own.

One reading of the free space an hour is enough for the date. Every session start takes one as well, so there is a date also
where no timer runs. One look a night (`disk_look`) says who has taken the space.

The rate is the middle one of the last three days. A clean-up by hand ends the days that count, so it hides nothing, and one
busy day after it is no alarm. What goes within 24 hours counts by itself only if as much again would reach the floor. That was
tried on 49 days of a machine that got tight three times (`tests/test_disk.py` has them)."""

import os
import time
from collections.abc import Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from statistics import median
from typing import Any, Final, Literal, NamedTuple, cast

from harness_core import files, host, paths
from harness_core.errors import HarnessError, render

__all__ = [
    "GB",
    "Date",
    "floor",
    "judge",
    "line",
    "needs",
    "note",
    "others",
    "read",
    "space",
    "told",
    "words",
]

GB: Final = 1 << 30
DAY: Final = 86_400
HOUR: Final = 3600
KEEP_S: Final = 30 * DAY
"""How long the readings are kept. The date needs three days, and a person wants to see where it began."""
EVERY_S: Final = 50 * 60
"""An hourly timer is a little early sometimes, and session starts come whenever they like."""
LATE_S: Final = 3 * DAY
"""After so long a look says nothing about today any more."""
_LEAST: Final = 0.05
"""The part of a disk that stays free on every machine. With less, the system itself gets into trouble."""
_CLEARED: Final = 0.05
"""When this part of the disk has become free from one day to the next, somebody has cleaned up."""
WARN_DAYS: Final = 5
_LOOKS: Final = 60
ERRORS: Final = (OSError, HarnessError, ValueError, KeyError, TypeError)
"""What can go wrong with a record that something else has changed."""

type Level = Literal["", "soon", "now"]
type Reading = tuple[float, int]


class Date(NamedTuple):
    level: Level
    # Days until less than the floor is free, zero below it, or infinity.
    days: float
    # What goes in a day.
    a_day: float
    floor: int


def folder(config: paths.HarnessPaths) -> Path:
    return config.state / "disk"


def _record(config: paths.HarnessPaths) -> Path:
    return folder(config) / "record.json"


def space(config: paths.HarnessPaths) -> tuple[int, int, int]:
    """The size of the disk that holds the home folder, what is taken, and what is free for its user."""
    said = os.statvfs(config.home)
    used = (said.f_blocks - said.f_bfree) * said.f_frsize
    return said.f_blocks * said.f_frsize, used, said.f_bavail * said.f_frsize


def read(config: paths.HarnessPaths) -> dict[str, Any]:
    """The readings of the free space, and the sums of the looks. Empty before the first."""
    said = cast(dict[str, Any], files.read_state(_record(config)))
    return {"free": said.get("free", []), "looks": said.get("looks", [])}


def note(
    config: paths.HarnessPaths, now: float, look: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """Keep a reading if the last one is old enough, and the sums of a look."""
    _, _, free = space(config)

    def add(said: Any) -> Any:
        rows = [row for row in said.get("free", []) if 0 <= now - row[0] < KEEP_S]
        if not rows or now - rows[-1][0] >= EVERY_S or look:
            rows.append([round(now), free])
        looks = [*said.get("looks", []), *([dict(look)] if look else [])][-_LOOKS:]
        return {"free": rows, "looks": looks}

    files.ensure_private_dir(folder(config))
    said = files.update_state(_record(config), add)
    return cast(dict[str, Any], said)


def _days(rows: Sequence[Reading], size: int, now: float) -> list[float]:
    """What went in each of the last three days, the newest first, as far as somebody has cleaned up in between."""
    points = [rows[-1]]
    for back in range(1, 4):
        old = [row for row in rows if row[0] <= now - back * DAY + HOUR]
        if not old or points[-1][0] - old[-1][0] < DAY / 2:
            break
        points.append(old[-1])
    found: list[float] = []
    for new, old in zip(points, points[1:]):
        lost = old[1] - new[1]
        if -lost >= size * _CLEARED:
            break
        found.append(lost / ((new[0] - old[0]) / DAY))
    return found


def judge(
    rows: Sequence[Reading], size: int, free: int, floor: int, now: float
) -> Date:
    """Whether somebody has to do something, and by when."""
    rows = [*(row for row in rows if row[0] < now), (now, free)]
    left = free - floor
    days = _days(rows, size, now)
    # One day alone says nothing yet. Of two, the smaller one is sure.
    a_day = median(days) if len(days) == 3 else min(days) if len(days) == 2 else 0.0
    until = max(0.0, left / a_day) if a_day > 0 else float("inf")
    if left <= 0:
        return Date("now", 0.0, max(a_day, 0.0), floor)
    lost = max(row[1] for row in rows if row[0] >= now - DAY) - free
    if lost >= left:
        return Date("now", left / lost, lost, floor)
    level: Level = "soon" if until <= WARN_DAYS else ""
    return Date(level, until, max(a_day, 0.0), floor)


def needs(config: paths.HarnessPaths) -> int:
    """What this machine needs next in one piece: T3 copies its database before each update and refuses one for which there
    is no room (`serviceLauncher.ts` in T3: 1.05 times the size and 256 MB)."""
    size = 0
    for name in ("statev2.sqlite", "statev2.sqlite-wal"):
        with suppress(OSError):
            size += (paths.t3_home(home=config.home) / "userdata" / name).stat().st_size
    return round(size * 1.05) + (256 << 20) if size else 0


def floor(config: paths.HarnessPaths, size: int) -> int:
    """How much has to stay free here: what T3 needs, what runs keep free by `[room]`, and a twentieth on every disk."""
    room: Any = host.settings(config).get("room", {})
    kept: Any = (
        cast(dict[str, Any], room).get("keep_free_disk_gb")
        if isinstance(room, dict)
        else 0
    )
    kept = kept * GB if isinstance(kept, int | float) else 0
    return round(max(needs(config), kept, size * _LEAST))


def gb(size: float) -> str:
    return f"{size / GB:.1f}" if 0 < abs(size) < 9.95 * GB else f"{size / GB:.0f}"


def words(date: Date, size: int, free: int, need: int = 0) -> str:
    """How it stands, in two sentences at most."""
    what = " for its next update" if date.floor == need else ""
    who = "T3 needs" if what else "should stay free"
    amount = f"{gb(date.floor)} GB"
    keeps = f"{who} {amount}{what}" if what else f"{amount} {who}"
    said = f"{gb(free)} of {gb(size)} GB are free"
    if not date.days:
        return f"{said}, and {keeps}."
    if date.a_day < GB / 2 or date.days > 60:
        return f"{said}."
    days = "less than a day" if date.days < 1 else f"about {date.days:.0f} days"
    return f"{said}. {gb(date.a_day)} GB go in a day, so in {days} it is too full: {keeps}."


def grown(looks: Sequence[Mapping[str, Any]]) -> tuple[float, dict[str, int]]:
    """What each owner took since a look about a week ago, or since the oldest that is a day away. The first number says
    how many days that is, and is zero if there is nothing to compare."""
    if not looks:
        return 0.0, {}
    last = looks[-1]
    before = [row for row in looks if last["at"] - row["at"] >= 0.8 * DAY]
    if not before:
        return 0.0, {}
    then = min(before, key=lambda row: abs(last["at"] - row["at"] - 7 * DAY))
    # What time ran out for is smaller than it really is, then or now. It says nothing about growth.
    unsure = {*last.get("cut", ()), *then.get("cut", ())}
    of = {
        name: size - then["owners"].get(name, 0)
        for name, size in last["owners"].items()
        if name not in unsure
    }
    return (last["at"] - then["at"]) / DAY, of


def others(config: paths.HarnessPaths) -> list[str]:
    """What else is nearly full: any other disk of this machine, or the number of files that the disk can hold."""
    found: list[str] = []
    seen = {os.stat(config.home).st_dev}
    home = os.statvfs(config.home)
    if home.f_files and home.f_favail < home.f_files * _LEAST:
        found.append("The disk can take hardly any more files, however small.")
    try:
        mounts = Path("/proc/self/mounts").read_text().splitlines()
    except OSError:
        return found
    for row in mounts:
        source, at, kind, *_ = row.split(" ")
        at = at.replace("\\040", " ")
        # A Windows disk stands there as 9p. Loop devices are always full, because nothing is ever written to them.
        real = source.startswith("/dev/") and not source.startswith("/dev/loop")
        if not (real or kind in ("9p", "drvfs") or at == "/dev/shm"):
            continue
        with suppress(OSError):
            device, said = os.stat(at).st_dev, os.statvfs(at)
            if device in seen or not said.f_blocks:
                continue
            seen.add(device)
            if (
                said.f_bavail < said.f_blocks * _LEAST
                and not said.f_flag & os.ST_RDONLY
            ):
                free = gb(said.f_bavail * said.f_frsize)
                found.append(
                    f"{at} has {free} of {gb(said.f_blocks * said.f_frsize)} GB free."
                )
    return found


def paused(config: paths.HarnessPaths) -> bool:
    """Whether somebody holds the pause file of this machine. Then nothing heavy starts, and a look is heavy."""
    room: Any = host.settings(config).get("room", {})
    file: Any = (
        cast(dict[str, Any], room).get("pause_file") if isinstance(room, dict) else None
    )
    return isinstance(file, str) and host.place(config, file).exists()


def told(config: paths.HarnessPaths) -> str:
    """The same line for whoever has come for something else. It keeps nothing and never fails."""
    try:
        return line(config, keep=False)
    except ERRORS as exc:
        return f"Disk warning · {render(exc)}"


def line(
    config: paths.HarnessPaths, now: float | None = None, *, keep: bool = True
) -> str:
    """One line for the start of a session, or nothing if nobody has to do anything."""
    now = time.time() if now is None else now
    said = read(config)
    # On a full disk nothing can be kept, and a session that may only read keeps nothing either. Both say the same.
    with suppress(OSError, HarnessError):
        said = note(config, now) if keep else said
    size, _, free = space(config)
    rows = cast(list[Reading], said["free"])
    date = judge(rows, size, free, floor(config, size), now)
    text = " ".join(others(config))
    if not date.level:
        return f"Disk: {text} Tell your user." if text else ""
    text = f"Disk: {words(date, size, free, needs(config))} {text}".rstrip()
    days, of = grown(said["looks"])
    most = sorted(((n, name) for name, n in of.items() if n >= GB), reverse=True)[:3]
    if most:
        named = ", ".join(f"{name} {gb(n)} GB" for n, name in most)
        text += f" Grown most in {days:.0f} days: {named}."
    looked = said["looks"][-1]["at"] if said["looks"] else 0
    if now - looked > LATE_S:
        text += " Who has taken it was not looked at lately: `harness disk look`."
    else:
        text += " Who has taken it: `harness disk`."
    return f"{text} Tell your user." if date.level == "now" else text
