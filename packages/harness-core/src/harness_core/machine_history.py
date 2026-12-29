"""A week of measurements for one local room. Only modules in the run receiver bundle may be used here."""

import fcntl
import math
import os
import struct
from functools import lru_cache
from pathlib import Path
from typing import Final
from zlib import crc32

from harness_core import files
from harness_core.errors import HarnessError

MINUTE: Final = 60
WEEK: Final = 7 * 24 * 3600
INTERVAL: Final = 10 * MINUTE
_SLOTS: Final = WEEK // INTERVAL + 1
"""A ring for each kind, in one file that never grows. The oldest and the newest can be partial."""
_STORE: Final = "fit-v1"
_DATA: Final = struct.Struct("<dddQd")
"""First and last second, peak CPU rate, peak bytes, and peak bytes for each busy core."""
_SLOT: Final = struct.Struct(f"<{_DATA.size}sI")
_EMPTY: Final = bytes(_DATA.size)
_SIZE: Final = _SLOTS * _SLOT.size
UNAVAILABLE: Final = (OSError, HarnessError, ValueError, OverflowError, struct.error)
type Evidence = dict[str, int | float]


def _save(folder: Path, now: float, cpu: float, memory: int, *, run: bool) -> bool:
    """One read-modify-write, never waiting for another writer or forcing a disk flush. A sum behind each row tells a write that
    broke off from a measurement. A run takes whole cores, and even one that mostly sleeps needs its full peak on the first. So
    the two are paired before anything is put together."""
    if not (0 < now < math.inf and 0 < cpu < math.inf and memory > 0):
        return False
    period = int(now) // INTERVAL
    offset = (0 if run else _SIZE) + period % _SLOTS * _SLOT.size
    ratio = memory / max(1.0, cpu) if run else 0.0
    fd = files.open_private_append(folder / _STORE)
    try:
        # Linux appends even with `pwrite` while O_APPEND is set: https://man7.org/linux/man-pages/man2/pwrite.2.html
        fcntl.fcntl(fd, fcntl.F_SETFL, fcntl.fcntl(fd, fcntl.F_GETFL) & ~os.O_APPEND)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        first = last = now
        old = os.pread(fd, _SLOT.size, offset)
        if len(old) == _SLOT.size:
            data, check = _SLOT.unpack(old)
            if crc32(data) == check:
                start, end, used, peak, per_core = _DATA.unpack(data)
                if int(start) // INTERVAL == period:
                    first, last = min(start, now), max(end, now)
                    cpu, memory = max(cpu, used), max(memory, peak)
                    ratio = max(ratio, per_core)
        data = _DATA.pack(first, last, cpu, memory, ratio)
        return os.pwrite(fd, _SLOT.pack(data, crc32(data)), offset) == _SLOT.size
    finally:
        os.close(fd)


def record_run(
    folder: Path, now: float, cpu_us: int | None, ran_s: float, peak_bytes: int | None
) -> bool:
    """CPU of one command group over its monotonic duration and the service peak through that command. A measurement that fails
    can't change the result of a run."""
    if (
        type(cpu_us) is not int
        or cpu_us <= 0
        or type(peak_bytes) is not int
        or peak_bytes <= 0
        or type(ran_s) not in (int, float)
        or not 0 < ran_s < math.inf
    ):
        return False
    try:
        cpu = cpu_us / (ran_s * 1_000_000)
        return _save(folder, now, cpu, peak_bytes, run=True)
    except UNAVAILABLE:
        return False


def record_agent(folder: Path, now: float, cpu: float, rss: int) -> bool:
    return _save(folder, now, cpu, rss, run=False)


_DAY: Final = 24 * 3600 // INTERVAL * _SLOT.size


@lru_cache(maxsize=2 * ((_SIZE + _DAY - 1) // _DAY))
def _checked(page: bytes) -> list[tuple[float, float, float, int, float]]:
    """Keep one week's pages per kind, by exact bytes. Always check ages against the current clock."""
    return [
        _DATA.unpack(data)
        for data, check in _SLOT.iter_unpack(page)
        if data != _EMPTY and crc32(data) == check
    ]


def _evidence(raw: bytes, now: float, runs: bool) -> Evidence:
    """One vote per occupied ten minutes. Nearest-rank p90 is the high for fewer than ten votes. A stretch at either end is left
    out as a whole if one of its peaks may be too old or in the future."""
    start = now - WEEK
    first, last = now, 0.0
    cpus: list[float] = []
    sizes: list[int] = []
    ratios: list[float] = []
    end = len(raw) - len(raw) % _SLOT.size
    for offset in range(0, end, _DAY):
        for lo, hi, cpu, memory, ratio in _checked(
            raw[offset : min(offset + _DAY, end)]
        ):
            if not (start < lo <= hi <= now and 0 < cpu < math.inf and memory > 0):
                continue
            if runs and not 0 < ratio < math.inf:
                continue
            if lo < first:
                first = lo
            if hi > last:
                last = hi
            cpus.append(cpu)
            sizes.append(memory)
            if runs:
                ratios.append(ratio)
    if not cpus:
        return {}
    rank = (9 * len(cpus) - 1) // 10
    result: Evidence = dict(
        samples=len(cpus),
        first_at=first,
        last_at=last,
        cpu_cores=sorted(cpus)[rank],
        memory_bytes=sorted(sizes)[rank],
    )
    if runs:
        result["bytes_per_core"] = sorted(ratios)[rank]
    return result


def evidence(folder: Path, now: float) -> dict[str, Evidence]:
    """Bounded by time, independent of the number of finished commands."""
    path = folder / _STORE
    if not path.is_file() or path.stat().st_size > 2 * _SIZE:
        return {}
    raw = files.read_bytes(path)
    result: dict[str, Evidence] = {}
    if raw and len(raw) <= 2 * _SIZE:
        if runs := _evidence(raw[:_SIZE], now, True):
            result["cores"] = runs
        if agents := _evidence(raw[_SIZE:], now, False):
            result["agents"] = agents
    return result
