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
    "SYSTEM",
    "Clock",
    "SystemClock",
    "filename_stamp",
    "format_line",
    "line",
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
    def now_ns(self) -> int: ...

    def monotonic_ns(self) -> int: ...


class SystemClock:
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
    if name is None:
        return system_zone(env)
    return _zone_by_key(name)


def utc_stamp(epoch_ns: int) -> str:
    seconds, rest = divmod(epoch_ns, _NS)
    moment = dt.datetime.fromtimestamp(seconds, dt.UTC)
    return f"{moment:%Y-%m-%dT%H:%M:%S}.{rest // 1_000_000:03d}Z"


def read_ns(*, clock: Clock = SYSTEM) -> int:
    try:
        value = clock.now_ns()
        if type(value) is int:
            return value
    except Exception:
        raise HarnessError("clock_unavailable") from None
    raise HarnessError("clock_unavailable")


def filename_stamp(*, clock: Clock = SYSTEM) -> str:
    try:
        stamp = utc_stamp(read_ns(clock=clock))
    except OSError, OverflowError, ValueError:
        raise HarnessError("clock_unavailable") from None
    return stamp.replace("-", "").replace(":", "") + "-" + uuid.uuid4().hex


def parse_utc_stamp(text: str) -> int:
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


def format_line(epoch_s: int, tz: dt.tzinfo) -> str:
    utc = dt.datetime.fromtimestamp(epoch_s, dt.UTC)
    local = utc.astimezone(tz)
    abbreviation = local.strftime("%Z")
    if local.date() == utc.date():
        return f"now {local:%H:%M:%S} {abbreviation} {local:%Y-%m-%d} ({utc:%H:%M:%S}Z)"
    return f"now {local:%H:%M:%S} {abbreviation} {local:%Y-%m-%d} ({utc:%Y-%m-%d %H:%M:%S}Z)"


def line(*, tz: dt.tzinfo | None = None, clock: Clock = SYSTEM) -> str:
    epoch_s = clock.now_ns() // _NS
    return format_line(epoch_s, tz if tz is not None else system_zone())


class _ClockParser(argparse.ArgumentParser):
    @override
    def error(self, message: str) -> Never:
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
