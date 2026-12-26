"""How full the disk of this machine is, when it will be too full at this rate, and who has to hear of it.

Too full is not zero. It is the floor below which the machine cannot do what it needs next: T3 copies its whole database
before each update, and heavy runs keep a reserve of their own.

One reading of the free space an hour is enough for the date. Every session start takes one as well, so there is a date also
where no timer runs. One look a night (`disk_look`) says who has taken the space.

The rate is the middle one of the last three days. A clean-up by hand ends the days that count, so it hides nothing, and one
busy day after it is no alarm. What goes within a day counts only if it goes on over three readings, or so fast that nobody can wait
for that. That was tried on 49 days of a machine that got tight three times, and on one day of five machines."""

import os
from collections.abc import Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from statistics import median
from typing import Any, Final, Literal, NamedTuple, cast

from harness_core import files, host, paths
from harness_core.errors import HarnessError

__all__ = [
    "ASKS",
    "GB",
    "Date",
    "alarm",
    "floor",
    "judge",
    "line",
    "needs",
    "note",
    "others",
    "read",
    "space",
    "words",
]

GB: Final = 1 << 30
DAY: Final = 86_400
HOUR: Final = 3600
ASKS: Final = "Tell your user."
"""How a line ends if somebody has to act now."""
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
_FEW_S: Final = 4 * HOUR
_SURE: Final = 3
"""In so many stretches between two readings it has to go on before anybody is told of the last hours."""
_LONG_S: Final = 3 * HOUR
"""One stretch says it alone if nobody has read the disk for so long."""
_AT_ONCE_S: Final = HOUR / 2
"""Except if it would be too full in this time."""
_HALF_S: Final = 12 * HOUR
"""Somebody has to act now if it is too full so soon, at the pace of the last few hours."""
_LOOKS: Final = 60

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
    # Whoever has just kept this very reading, rounded to a second, has not read twice.
    rows = [*(row for row in rows if now - row[0] >= 60), (now, free)]
    left = free - floor
    days = _days(rows, size, now)
    # One day alone says nothing yet. Of two, the smaller one is sure.
    a_day = median(days) if len(days) == 3 else min(days) if len(days) == 2 else 0.0
    until = max(0.0, left / a_day) if a_day > 0 else float("inf")
    if left <= 0:
        return Date("now", 0.0, max(a_day, 0.0), floor)
    # What comes and goes, as copies of databases do, falls for an hour or two and is back. So the pace is that of the stretch
    # between two readings in which the least went, of the last three.
    paces, last, sure = list[float](), rows[-1], False
    for row in reversed(rows):
        if (took := last[0] - row[0]) >= EVERY_S:
            paces.append((row[1] - last[1]) / took)
            last = row
            if sure := len(paces) == _SURE or took >= _LONG_S:
                break
    pace = min(paces) if sure else 0.0
    # Whoever waits so long to be sure is too late if it goes so fast. If nobody has read it for hours, the last reading before
    # says how fast.
    few = [row for row in rows if row[0] >= now - _FEW_S]
    at, top = max(few if len(few) > 1 else rows[-2:], key=lambda row: (row[1], row[0]))
    fast = (top - free) / max(now - at, HOUR)
    if at_once := left <= max(pace, fast) * _AT_ONCE_S:
        pace = max(pace, fast)
    # As long as it was as low lately and came back, that is no news. If it was too full then, somebody has cleared it, and that
    # says nothing about a swing.
    since = max((row[0] for row in rows if row[1] <= floor), default=0.0)
    lately = [row[1] for row in rows if max(since, now - 3 * DAY) < row[0] < now - _FEW_S]  # fmt: skip
    if left <= pace * _HALF_S and (at_once or free < min(lately, default=size)):
        return Date("now", left / pace / DAY, pace * DAY, floor)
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
    room: Any = {}
    # What is wrong with that file is said by those who need it. A full disk is full without it, too.
    with suppress(HarnessError):
        room = host.settings(config).get("room", {})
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
    what = " for its next update" if need and date.floor == need else ""
    who = "T3 needs" if what else "should stay free"
    amount = f"{gb(date.floor)} GB"
    keeps = f"{who} {amount}{what}" if what else f"{amount} {who}"
    said = f"{gb(free)} of {gb(size)} GB are free"
    if not date.days:
        return f"{said}, and {keeps}."
    if date.level == "now":
        n = max(1, round(date.days * 24))
        return f"{said}. At the pace of the last hours it is too full in about {n} hour{'s'[: n > 1]}: {keeps}."  # fmt: skip
    if date.a_day < GB / 2 or date.days > 60:
        return f"{said}."
    n = round(date.days)
    days = "less than a day" if date.days < 1 else f"about {n} day{'s'[: n > 1]}"
    return f"{said}. {gb(date.a_day)} GB go in a day, so in {days} it is too full: {keeps}."


def grown(looks: Sequence[Mapping[str, Any]]) -> tuple[float, dict[str, int]]:
    """What each owner took since a look about a week ago, or since the oldest that is a day away. The first number says
    how many days that is, and is zero if there is nothing to compare.

    A look for which the time ran out is compared with none: nobody knows which of its numbers are whole. Neither is one
    by other rules, because there the same folder can have had another owner."""
    if not looks or looks[-1].get("cut"):
        return 0.0, {}
    last = looks[-1]
    before = [
        row
        for row in looks
        if last["at"] - row["at"] >= 0.8 * DAY
        and not row.get("cut")
        and row.get("rules") == last.get("rules")
    ]
    if not before:
        return 0.0, {}
    then = min(before, key=lambda row: abs(last["at"] - row["at"] - 7 * DAY))
    of = {name: n - then["owners"].get(name, 0) for name, n in last["owners"].items()}
    return (last["at"] - then["at"]) / DAY, of


def others(
    config: paths.HarnessPaths, mounts: Path = Path("/proc/self/mounts")
) -> dict[str, str]:
    """What else is nearly full: any other disk of this machine, or the number of files that a disk can hold. By what each
    is called here, so that one of them can be told from the next."""
    home = os.stat(config.home).st_dev
    disks = {home: ("The disk", os.statvfs(config.home))}
    try:
        rows = mounts.read_text().splitlines()
    except OSError:
        rows = []
    for row in rows:
        source, at, kind, *_ = row.split(" ")
        at = at.replace("\\040", " ")
        # A Windows disk stands there as 9p. Loop devices are always full, because nothing is ever written to them.
        real = source.startswith("/dev/") and not source.startswith("/dev/loop")
        if real or kind in ("9p", "drvfs") or at == "/dev/shm":
            with suppress(OSError):
                disks.setdefault(os.stat(at).st_dev, (at, os.statvfs(at)))
    found: dict[str, str] = {}
    for device, (name, said) in disks.items():
        if said.f_flag & os.ST_RDONLY:
            continue
        if said.f_files and said.f_favail < said.f_files * _LEAST:
            why = f"{name} can take hardly any more files, however small."
            found[f"files of {name}"] = why
        if device != home and said.f_bavail < said.f_blocks * _LEAST:
            free, size = said.f_bavail * said.f_frsize, said.f_blocks * said.f_frsize
            found[name] = f"{name} has {gb(free)} of {gb(size)} GB free."
    return found


def _today(
    config: paths.HarnessPaths, said: Mapping[str, Any], now: float
) -> tuple[Date, int, int]:
    size, _, free = space(config)
    rows = cast(list[Reading], said["free"])
    return judge(rows, size, free, floor(config, size), now), size, free


def alarm(
    config: paths.HarnessPaths, said: Mapping[str, Any], now: float
) -> dict[str, str]:
    """Why somebody has to act now, for each disk by itself. Nothing before that: soon is not today."""
    date, size, free = _today(config, said, now)
    here = {"home": words(date, size, free, needs(config))}
    return (here if date.level == "now" else {}) | others(config)


def line(
    config: paths.HarnessPaths, said: Mapping[str, Any], now: float, *, keep: bool
) -> str:
    """Whether the disk is too full, or soon is, by what was `read` of it. Nothing if nobody has to do anything."""
    rows = said["free"]
    if keep and (not rows or not 0 <= now - rows[-1][0] < EVERY_S):
        # On a full disk nothing can be kept, and a session that may only read keeps nothing either. Both say the same.
        with suppress(OSError, HarnessError):
            said = note(config, now)
    date, size, free = _today(config, said, now)
    text = also = " ".join(others(config).values())
    if not date.level:
        return f"{text} {ASKS}" if text else ""
    text = f"{words(date, size, free, needs(config))} {text}".rstrip()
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
    return f"{text} {ASKS}" if date.level == "now" or also else text
