"""The harness clock: one wall-clock reading per call, shown in UTC and in a given IANA zone, plus monotonic durations.

- Every value derived from "now" comes from one `Clock.now_ns` reading, so UTC and local time never straddle a second.
- Durations use `Clock.monotonic_ns` only. A wall clock that steps backwards never gives a negative duration.
- The zone is always a parameter. ``None`` means the system zone; nothing is hard-coded.
- Zones come from the system tz database through `zoneinfo`, the same files `date(1)` reads, so the abbreviations agree
  with the hooks' POSIX ``sh`` clock.

The clock line, which the ``sh`` clock must print byte for byte (see `CONFORMANCE_CASES`)::

    now HH:MM:SS <ABBR> YYYY-MM-DD (HH:MM:SSZ)               when the local date equals the UTC date
    now HH:MM:SS <ABBR> YYYY-MM-DD (YYYY-MM-DD HH:MM:SSZ)    when they differ

Run ``python -m harness_core.clock [--epoch N] [--zone NAME]`` to print the line for a given second and zone.
"""

import argparse
import calendar
import datetime as dt
import os
import re
import stat
import sys
import time
import uuid
import zoneinfo
from collections.abc import Mapping
from typing import Final, Never, Protocol, override

from harness_core.errors import HarnessError, value_free_main

__all__ = [
    "CONFORMANCE_CASES",
    "SYSTEM",
    "Clock",
    "ManualClock",
    "SystemClock",
    "elapsed_ms",
    "filename_stamp",
    "format_line",
    "line",
    "local_date",
    "parse_utc_stamp",
    "read_ns",
    "system_zone",
    "utc_stamp",
    "zone",
]

_NS: Final = 1_000_000_000
_STAMP_RE: Final = re.compile(
    r"(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})\.(\d{3})Z"
)


class Clock(Protocol):
    """A source of wall time (nanoseconds since the epoch) and monotonic time (nanoseconds, arbitrary origin)."""

    def now_ns(self) -> int: ...

    def monotonic_ns(self) -> int: ...


class SystemClock:
    """The real clock."""

    def now_ns(self) -> int:
        try:
            return time.time_ns()
        except OSError:
            raise HarnessError("clock_unavailable") from None

    def monotonic_ns(self) -> int:
        try:
            return time.monotonic_ns()
        except OSError:
            raise HarnessError("clock_unavailable") from None


SYSTEM: Final[Clock] = SystemClock()


class ManualClock:
    """A clock for tests. `set` moves wall time anywhere, backwards included; `advance` moves both clocks forward."""

    def __init__(self, epoch_ns: int, monotonic_ns: int = 0) -> None:
        self._now = epoch_ns
        self._monotonic = monotonic_ns

    def now_ns(self) -> int:
        return self._now

    def monotonic_ns(self) -> int:
        return self._monotonic

    def set(self, epoch_ns: int) -> None:
        self._now = epoch_ns

    def advance(self, seconds: float) -> None:
        if seconds < 0:
            raise ValueError(
                "advance only moves forward; use set() to move wall time back"
            )
        step = round(seconds * _NS)
        self._now += step
        self._monotonic += step


def _zone_by_key(key: str, *, var: str | None = None) -> zoneinfo.ZoneInfo:
    detail = {"var": var} if var else None
    try:
        return zoneinfo.ZoneInfo(key)
    except zoneinfo.ZoneInfoNotFoundError:
        raise HarnessError("clock_zone_unknown", detail=detail) from None
    except ValueError, TypeError:
        raise HarnessError("clock_zone_invalid", detail=detail) from None
    except OSError:
        raise HarnessError("clock_zone_unknown", detail=detail) from None


def _open_zone(path: str, flags: int) -> int:
    """Follow system zone symlinks, but never block opening a pipe or read a device."""
    fd = os.open(path, flags | os.O_NONBLOCK | os.O_CLOEXEC)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise HarnessError("clock_system_zone_unknown")
        return fd
    except BaseException:
        os.close(fd)
        raise


def _zone_from_file(path: str, key: str | None) -> zoneinfo.ZoneInfo:
    try:
        with open(path, "rb", opener=_open_zone) as handle:
            return zoneinfo.ZoneInfo.from_file(handle, key=key)
    except OSError, ValueError:
        raise HarnessError("clock_system_zone_unknown", paths=[path]) from None


def _key_from_target(target: str) -> str | None:
    marker = "zoneinfo/"
    index = target.rfind(marker)
    return target[index + len(marker) :] if index >= 0 else None


def system_zone(
    env: Mapping[str, str] | None = None,
    *,
    localtime: str = "/etc/localtime",
    timezone_file: str = "/etc/timezone",
) -> zoneinfo.ZoneInfo:
    """The system's zone, in the order libc uses it.

    1. ``TZ``: ``""`` is UTC (as in libc); a leading ``:`` is dropped; an absolute path is read as a TZif file; any
       other value must be an IANA key. A POSIX rule string such as ``XXX-5`` is refused, never guessed.
    2. The target of the ``/etc/localtime`` symlink, from its last ``zoneinfo/`` on (Linux and macOS alike), or the
       file itself read as TZif.
    3. ``/etc/timezone`` (Debian), when ``/etc/localtime`` is missing.

    Otherwise `HarnessError` ``clock_system_zone_unknown``."""
    environ = os.environ if env is None else env
    if "TZ" in environ:
        value = environ["TZ"]
        value = value[1:] if value.startswith(":") else value
        if value == "":
            return _zone_by_key("UTC", var="TZ")
        if value.startswith("/"):
            return _zone_from_file(value, _key_from_target(value))
        return _zone_by_key(value, var="TZ")
    try:
        target = os.readlink(localtime)
    except FileNotFoundError:
        target = None
        if not os.path.lexists(localtime):
            return _zone_from_timezone_file(timezone_file)
    except OSError:
        target = None
    if target is not None:
        key = _key_from_target(target)
        if key:
            try:
                return zoneinfo.ZoneInfo(key)
            except zoneinfo.ZoneInfoNotFoundError, ValueError, OSError:
                pass
    return _zone_from_file(localtime, None)


def _zone_from_timezone_file(path: str) -> zoneinfo.ZoneInfo:
    try:
        with open(path, encoding="utf-8", opener=_open_zone) as handle:
            key = handle.read(256).strip()
    except OSError, UnicodeDecodeError:
        raise HarnessError("clock_system_zone_unknown") from None
    if not key:
        raise HarnessError("clock_system_zone_unknown")
    return _zone_by_key(key)


def zone(
    name: str | None = None, *, env: Mapping[str, str] | None = None
) -> zoneinfo.ZoneInfo:
    """The zone for an IANA name (for example the user's configured time zone), or the system zone for ``None``.

    Unknown names give ``clock_zone_unknown``; malformed ones (absolute paths, ``..``) give ``clock_zone_invalid``."""
    if name is None:
        return system_zone(env)
    return _zone_by_key(name)


def utc_stamp(epoch_ns: int) -> str:
    """The one format for every ``<utc>`` field: ``YYYY-MM-DDTHH:MM:SS.mmmZ`` (UTC, milliseconds, truncated)."""
    seconds, rest = divmod(epoch_ns, _NS)
    moment = dt.datetime.fromtimestamp(seconds, dt.UTC)
    return f"{moment:%Y-%m-%dT%H:%M:%S}.{rest // 1_000_000:03d}Z"


def read_ns(*, clock: Clock = SYSTEM) -> int:
    """One validated reading for publishers. A backend failure never supplies a fallback."""
    try:
        value = clock.now_ns()
        if type(value) is int:
            return value
    except Exception:
        raise HarnessError("clock_unavailable") from None
    raise HarnessError("clock_unavailable")


def filename_stamp(*, clock: Clock = SYSTEM) -> str:
    """A portable UTC millisecond stamp. Still use exclusive creation at the destination."""
    try:
        stamp = utc_stamp(read_ns(clock=clock))
    except OSError, OverflowError, ValueError:
        raise HarnessError("clock_unavailable") from None
    return stamp.replace("-", "").replace(":", "") + "-" + uuid.uuid4().hex


def parse_utc_stamp(text: str) -> int:
    """The epoch nanoseconds of a `utc_stamp`. Anything else gives ``clock_stamp_invalid``."""
    match = _STAMP_RE.fullmatch(text) if type(text) is str else None
    if match is None:
        raise HarnessError("clock_stamp_invalid")
    year, month, day, hour, minute, second, millis = (
        int(part) for part in match.groups()
    )
    try:
        dt.datetime(year, month, day, hour, minute, second)
    except ValueError:
        raise HarnessError("clock_stamp_invalid") from None
    return (
        calendar.timegm((year, month, day, hour, minute, second, 0, 0, 0)) * _NS
        + millis * 1_000_000
    )


def local_date(epoch_ns: int, tz: dt.tzinfo) -> dt.date:
    """The calendar date of an instant in a zone (the journal's day file)."""
    return dt.datetime.fromtimestamp(epoch_ns // _NS, tz).date()


def format_line(epoch_s: int, tz: dt.tzinfo) -> str:
    """The clock line for one whole second in one zone."""
    utc = dt.datetime.fromtimestamp(epoch_s, dt.UTC)
    local = utc.astimezone(tz)
    abbreviation = local.strftime("%Z")
    if local.date() == utc.date():
        return f"now {local:%H:%M:%S} {abbreviation} {local:%Y-%m-%d} ({utc:%H:%M:%S}Z)"
    return f"now {local:%H:%M:%S} {abbreviation} {local:%Y-%m-%d} ({utc:%Y-%m-%d %H:%M:%S}Z)"


def line(*, tz: dt.tzinfo | None = None, clock: Clock = SYSTEM) -> str:
    """The clock line for now: one reading, floored to the second as ``date +%s`` does."""
    epoch_s = clock.now_ns() // _NS
    return format_line(epoch_s, tz if tz is not None else system_zone())


def elapsed_ms(start_ns: int, *, clock: Clock = SYSTEM) -> float:
    """Milliseconds since a `Clock.monotonic_ns` reading."""
    return (clock.monotonic_ns() - start_ns) / 1_000_000


# Seconds and zones the hooks' sh clock must print identically to `format_line`. They cover both line forms, the UTC
# and local midnights, DST starts and ends (including a half-hour DST shift), a leap day, quarter- and half-hour
# offsets on both sides of UTC, numeric abbreviations and the epoch.
CONFORMANCE_CASES: Final[tuple[tuple[int, str], ...]] = (
    (0, "UTC"),
    (1_709_164_800, "UTC"),  # 2024-02-29 00:00:00Z, a leap day
    (1_711_846_799, "Europe/Berlin"),  # one second before the 2024 spring-forward
    (1_711_846_800, "Europe/Berlin"),  # the spring-forward itself
    (1_729_990_799, "Europe/Berlin"),  # one second before the 2024 fall-back
    (1_729_990_800, "Europe/Berlin"),  # the fall-back
    (
        1_735_689_599,
        "Europe/Berlin",
    ),  # 2024-12-31 23:59:59Z: local date already the next day
    (1_735_686_000, "Europe/Berlin"),  # local midnight, UTC still the day before
    (1_710_054_000, "America/New_York"),  # 2024 spring-forward
    (1_730_613_600, "America/New_York"),  # 2024 fall-back
    (1_735_700_400, "America/New_York"),  # UTC date ahead of the local date
    (1_717_200_000, "America/Sao_Paulo"),  # a numeric abbreviation (-03)
    (1_717_200_000, "America/St_Johns"),  # -02:30 in summer
    (1_704_067_200, "America/St_Johns"),  # -03:30 in winter
    (1_717_200_000, "Asia/Kathmandu"),  # +05:45
    (1_704_046_500, "Asia/Kathmandu"),  # local midnight, UTC still the day before
    (
        1_712_420_999,
        "Australia/Adelaide",
    ),  # one second before the 2024 DST end (+10:30)
    (1_712_421_000, "Australia/Adelaide"),  # the DST end (+09:30)
    (1_712_415_599, "Australia/Lord_Howe"),  # one second before the 2024 DST end (+11)
    (1_712_415_600, "Australia/Lord_Howe"),  # the DST end: a half-hour shift (+10:30)
    (1_717_200_000, "Pacific/Chatham"),  # +12:45
    (1_735_646_400, "Pacific/Chatham"),  # +13:45, local date ahead of UTC
    (1_735_689_600, "Pacific/Kiritimati"),  # +14:00
    (1_735_689_600, "Pacific/Pago_Pago"),  # -11:00
)


class _ClockParser(argparse.ArgumentParser):
    @override
    def error(self, message: str) -> Never:
        # argparse's diagnostic can contain arbitrary input. Preserve the usage status.
        self.exit(2, "error code=clock_cli_invalid\n")


def _main() -> int:
    parser = _ClockParser(
        prog="python -m harness_core.clock", description="Print the clock line."
    )
    parser.add_argument(
        "--epoch", type=int, default=None, help="seconds since the epoch (default: now)"
    )
    parser.add_argument(
        "--zone", default=None, help="IANA zone name (default: the system zone)"
    )
    options = parser.parse_args()
    epoch: int | None = options.epoch
    name: str | None = options.zone
    tz = zone(name)
    sys.stdout.write(
        (format_line(epoch, tz) if epoch is not None else line(tz=tz)) + "\n"
    )
    return 0


if __name__ == "__main__":
    sys.exit(value_free_main(_main))
