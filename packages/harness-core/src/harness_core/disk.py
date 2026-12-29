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
KEEP_S: Final = 30 * DAY
EVERY_S: Final = 50 * 60
LATE_S: Final = 3 * DAY
_LEAST: Final = 0.05
_CLEARED: Final = 0.05
WARN_DAYS: Final = 5
_FEW_S: Final = 4 * HOUR
_SURE: Final = 3
_LONG_S: Final = 3 * HOUR
_AT_ONCE_S: Final = HOUR / 2
_HALF_S: Final = 12 * HOUR
_LOOKS: Final = 60

type Level = Literal["", "soon", "now"]
type Reading = tuple[float, int]


class Date(NamedTuple):
    level: Level
    days: float
    a_day: float
    floor: int


def folder(config: paths.HarnessPaths) -> Path:
    return config.state / "disk"


def _record(config: paths.HarnessPaths) -> Path:
    return folder(config) / "record.json"


def space(config: paths.HarnessPaths) -> tuple[int, int, int]:
    said = os.statvfs(config.home)
    used = (said.f_blocks - said.f_bfree) * said.f_frsize
    return said.f_blocks * said.f_frsize, used, said.f_bavail * said.f_frsize


def read(config: paths.HarnessPaths) -> dict[str, Any]:
    said = cast(dict[str, Any], files.read_state(_record(config)))
    return {"free": said.get("free", []), "looks": said.get("looks", [])}


def note(
    config: paths.HarnessPaths, now: float, look: Mapping[str, Any] | None = None
) -> dict[str, Any]:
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
    rows = [*(row for row in rows if now - row[0] >= 60), (now, free)]
    left = free - floor
    days = _days(rows, size, now)
    a_day = median(days) if len(days) == 3 else min(days) if len(days) == 2 else 0.0
    until = max(0.0, left / a_day) if a_day > 0 else float("inf")
    if left <= 0:
        return Date("now", 0.0, max(a_day, 0.0), floor)
    paces, last, sure = list[float](), rows[-1], False
    for row in reversed(rows):
        if (took := last[0] - row[0]) >= EVERY_S:
            paces.append((row[1] - last[1]) / took)
            last = row
            if sure := len(paces) == _SURE or took >= _LONG_S:
                break
    pace = min(paces) if sure else 0.0
    few = [row for row in rows if row[0] >= now - _FEW_S]
    at, top = max(few if len(few) > 1 else rows[-2:], key=lambda row: (row[1], row[0]))
    fast = (top - free) / max(now - at, HOUR)
    if at_once := left <= max(pace, fast) * _AT_ONCE_S:
        pace = max(pace, fast)
    since = max((row[0] for row in rows if row[1] <= floor), default=0.0)
    lately = [row[1] for row in rows if max(since, now - 3 * DAY) < row[0] < now - _FEW_S]  # fmt: skip
    if left <= pace * _HALF_S and (at_once or free < min(lately, default=size)):
        return Date("now", left / pace / DAY, pace * DAY, floor)
    level: Level = "soon" if until <= WARN_DAYS else ""
    return Date(level, until, max(a_day, 0.0), floor)


def needs(config: paths.HarnessPaths) -> int:
    size = 0
    for name in ("statev2.sqlite", "statev2.sqlite-wal"):
        with suppress(OSError):
            size += (paths.t3_home(home=config.home) / "userdata" / name).stat().st_size
    return round(size * 1.05) + (256 << 20) if size else 0


def floor(config: paths.HarnessPaths, size: int) -> int:
    room: Any = {}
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
    home = os.stat(config.home).st_dev
    disks = {home: ("The disk", os.statvfs(config.home))}
    try:
        rows = mounts.read_text().splitlines()
    except OSError:
        rows = []
    for row in rows:
        source, at, kind, *_ = row.split(" ")
        at = at.replace("\\040", " ")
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
    date, size, free = _today(config, said, now)
    here = {"home": words(date, size, free, needs(config))}
    return (here if date.level == "now" else {}) | others(config)


def line(
    config: paths.HarnessPaths, said: Mapping[str, Any], now: float, *, keep: bool
) -> str:
    rows = said["free"]
    if keep and (not rows or not 0 <= now - rows[-1][0] < EVERY_S):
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
