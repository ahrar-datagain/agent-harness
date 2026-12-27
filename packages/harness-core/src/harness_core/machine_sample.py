"""Whole-host readings independent of run permissions. Missing counters stay absent.

The CLI table needs cores, cpu_pct, memory_free_gb, disk_free_gb and disk_wait.
Missing pressure measurements do not imply an idle machine. A shared boot
identity groups distinct logins to one kernel.
"""

import hashlib
import json
import os
import sys
import time
from contextlib import suppress
from pathlib import Path
from typing import Any, Final, cast

from harness_core import files, host, listener_cost, paths
from harness_core.errors import HarnessError

type Row = dict[str, Any]
PERIOD: Final = 60
STALE: Final = 300
_GIB: Final = 1 << 30
_STATE: Final = "machine.json"
_MISSING: Final = (OSError, ValueError, LookupError, TypeError, OverflowError)


def _linux(home: Path, row: Row, ticks: Row) -> None:
    """Counters for one filesystem device. Adding a partition to its parent would count it twice."""
    proc = Path("/proc")
    with suppress(*_MISSING):
        ticks["boot"] = (proc / "sys/kernel/random/boot_id").read_bytes().strip()
    with suppress(*_MISSING):
        with (proc / "stat").open("rb") as f:
            values = list(map(int, f.readline().split()[1:9]))
        # Guest time is already included in user time. I/O wait leaves a core idle.
        ticks["cpu"] = [sum(values), values[3] + values[4]]
    with suppress(*_MISSING):
        for line in (proc / "meminfo").read_bytes().splitlines():
            key, _, rest = line.partition(b":")
            if key in (b"MemAvailable", b"MemTotal"):
                field = (
                    "memory_free_gb" if key == b"MemAvailable" else "memory_total_gb"
                )
                row[field] = round(int(rest.split()[0]) / (1 << 20), 2)
    for which, field in (
        ("cpu", "cpu_wait"),
        ("memory", "memory_wait"),
        ("io", "disk_wait"),
    ):
        with suppress(*_MISSING):
            line = (proc / "pressure" / which).read_text().splitlines()[0]
            if line.startswith("some "):
                row[field] = float(line.split("avg60=", 1)[1].split()[0])
    with suppress(*_MISSING):
        dev = home.stat().st_dev
        device = f"{os.major(dev)}:{os.minor(dev)}"
        counters = (Path("/sys/dev/block") / device / "stat").read_text().split()
        read, _, rsectors, rms, written, _, wsectors, wms = map(int, counters[:8])
        ticks["device"] = device
        ticks["disk"] = [512 * rsectors, 512 * wsectors, read + written, rms + wms]
    with suppress(*_MISSING):
        incoming = outgoing = 0
        for line in (proc / "net/dev").read_bytes().splitlines()[2:]:
            name, _, body = line.partition(b":")
            if name.strip() != b"lo":
                fields = body.split()
                incoming += int(fields[0])
                outgoing += int(fields[8])
        ticks["net"] = [incoming, outgoing]


def _mac(row: Row, ticks: Row) -> None:
    """Use the same Mach counters as vm_stat and iostat. Do not start subprocesses."""
    import ctypes as ct

    lib = ct.CDLL(None)
    with suppress(*_MISSING):
        buf = ct.create_string_buffer(64)
        size = ct.c_size_t(ct.sizeof(buf))
        if not lib.sysctlbyname(b"kern.bootsessionuuid", buf, ct.byref(size), None, 0):
            ticks["boot"] = buf.value
    with suppress(*_MISSING):
        total = ct.c_uint64()
        size = ct.c_size_t(ct.sizeof(total))
        if not lib.sysctlbyname(
            b"hw.memsize", ct.byref(total), ct.byref(size), None, 0
        ):
            row["memory_total_gb"] = round(total.value / _GIB, 2)
    port = lib.mach_host_self()
    try:
        # HOST_CPU_LOAD_INFO and HOST_VM_INFO, in natural_t words.
        data = (ct.c_uint32 * 15)()
        count = ct.c_uint32(4)
        if not lib.host_statistics(port, 3, data, ct.byref(count)) and count.value == 4:
            ticks["cpu"] = [sum(data[:4]), data[2]]
        count.value = len(data)
        if not lib.host_statistics(port, 2, data, ct.byref(count)) and count.value >= 3:
            # The first word already includes speculative pages.
            row["memory_free_gb"] = round(
                (data[0] + data[2]) * os.sysconf("SC_PAGE_SIZE") / _GIB, 2
            )
    finally:
        lib.mach_port_deallocate(ct.c_uint32.in_dll(lib, "mach_task_self_"), port)


def _read(home: Path) -> Row:
    row: Row = {"cores": os.cpu_count() or 1, "at": time.time()}
    ticks: Row = {"clock": time.monotonic()}
    with suppress(OSError):
        row["load"] = round(os.getloadavg()[0], 2)
    with suppress(OSError):
        space = os.statvfs(home)
        row["disk_free_gb"] = round(space.f_bavail * space.f_frsize / _GIB, 2)
        row["disk_total_gb"] = round(space.f_blocks * space.f_frsize / _GIB, 2)
    if sys.platform == "darwin":
        with suppress(*_MISSING, AttributeError):
            _mac(row, ticks)
    elif sys.platform == "linux":
        _linux(home, row, ticks)
    if boot := ticks.pop("boot", b""):
        row["id"] = hashlib.sha256(boot).hexdigest()[:32]
    return {"row": row, "ticks": ticks}


def _delta(old: Row, new: Row, key: str) -> list[int]:
    delta = [y - x for x, y in zip(old[key], new[key], strict=True)]
    if any(x < 0 for x in delta):
        raise ValueError("counter reset")
    return delta


def _rates(previous: Row, current: Row) -> None:
    row = current["row"]
    if previous.get("row", {}).get("id") != row.get("id"):
        return
    old, new = previous.get("ticks", {}), current["ticks"]
    dt = new["clock"] - old.get("clock", new["clock"])
    if not 0 < dt < STALE:
        return
    with suppress(*_MISSING):
        total, idle = _delta(old, new, "cpu")
        if total and idle <= total:
            row["idle_cores"] = round(row["cores"] * idle / total, 2)
            row["cpu_pct"] = round(100 * (total - idle) / total, 2)
    with suppress(*_MISSING):
        if old["device"] == new["device"]:
            read, written, count, ms = _delta(old, new, "disk")
            row["read_bps"], row["write_bps"] = round(read / dt), round(written / dt)
            if count:
                row["latency_ms"] = round(ms / count, 3)
    with suppress(*_MISSING):
        seen, sent = _delta(old, new, "net")
        row["receive_bps"], row["send_bps"] = round(seen / dt), round(sent / dt)


def _last(state: Path) -> Row:
    with suppress(
        HarnessError, OSError, ValueError, TypeError, AttributeError, KeyError
    ):
        saved = cast(Row, files.read_state(listener_cost.folder(state) / _STATE))
        if isinstance(saved.get("row"), dict) and isinstance(saved.get("ticks"), dict):
            if 0 <= time.time() - saved["row"]["at"] < STALE:
                return saved
    return {}


def tend(config: paths.HarnessPaths) -> None:
    """Called by the existing listener. Save one sample and its counters, without scheduling any other work."""
    previous = _last(config.state)
    if previous and time.time() - previous["row"]["at"] < PERIOD:
        return
    current = _read(config.home)
    _rates(previous, current)
    folder = config.ensure_state_dir(listener_cost.folder(config.state))
    files.atomic_write(folder / _STATE, json.dumps(current).encode(), durable=False)


def report(config: paths.HarnessPaths) -> Row:
    """At a cold start only, take two readings for the explicit command. The listener never waits."""
    sample = _last(config.state)
    if not sample or "cpu_pct" not in sample["row"]:
        before = _read(config.home)
        time.sleep(0.2)
        sample = _read(config.home)
        _rates(before, sample)
    return {**sample["row"], **host.machine_cutoffs(config)}
