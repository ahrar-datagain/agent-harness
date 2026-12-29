import hashlib
import json
import os
import sys
import time
from contextlib import suppress
from pathlib import Path
from typing import Any, Final, cast

from harness_core import _directories, files, host, listener_cost, paths
from harness_core.errors import HarnessError

type Row = dict[str, Any]
PERIOD: Final = 60
STALE: Final = 300
_GIB: Final = 1 << 30
_STATE: Final = "machine.json"
_MISSING: Final = (OSError, ValueError, LookupError, TypeError, OverflowError)


def _wait(path: Path) -> float | None:
    with suppress(*_MISSING):
        line = path.read_text().splitlines()[0]
        if line.startswith("some "):
            value = float(line.split("avg60=", 1)[1].split()[0])
            if 0 <= value <= 100:
                return value
    return None


def cpu_wait() -> float | None:
    if sys.platform != "linux":
        return None
    from harness_core import run_service

    with suppress(*_MISSING, HarnessError):
        proc = listener_cost.t3_proc()
        app = Path(run_service.group_of("app-t3code.slice"))
        if (wait := _wait(app / "app-t3code-agents.slice/cpu.pressure")) is not None:
            return wait
        for line in (proc / "cgroup").read_text().splitlines():
            if not line.startswith("0::/") or "/.." in line:
                continue
            server = Path("/sys/fs/cgroup" + line[3:])
            if (wait := _wait(server / "cpu.pressure")) is not None:
                return wait
    return _wait(Path("/proc/pressure/cpu"))


def _linux(home: Path, row: Row, ticks: Row) -> None:
    """Counters for one filesystem device. Adding a partition to its parent would count it twice. Waiting for I/O leaves a core
    idle."""
    proc = Path("/proc")
    with suppress(*_MISSING):
        ticks["boot"] = (proc / "sys/kernel/random/boot_id").read_bytes().strip()
    with suppress(*_MISSING):
        with (proc / "stat").open("rb") as f:
            values = list(map(int, f.readline().split()[1:9]))
        # The time of guests is in that of the user already: https://github.com/torvalds/linux/blob/master/kernel/sched/cputime.c
        ticks["cpu"] = [sum(values), values[3] + values[4]]
    with suppress(*_MISSING):
        for line in (proc / "meminfo").read_bytes().splitlines():
            key, _, rest = line.partition(b":")
            if key in (b"MemAvailable", b"MemTotal"):
                field = (
                    "memory_free_gb" if key == b"MemAvailable" else "memory_total_gb"
                )
                row[field] = round(int(rest.split()[0]) / (1 << 20), 2)
    for field, wait in (
        ("cpu_wait", cpu_wait()),
        ("memory_wait", _wait(proc / "pressure/memory")),
        ("disk_wait", _wait(proc / "pressure/io")),
    ):
        if wait is not None:
            row[field] = wait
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


def _mac_io(ticks: Row) -> None:
    """Read block-driver statistics directly, avoiding mounted APFS volumes that share a disk. A disk image can lack a counter
    and is left out. The set of devices is compared before a difference is taken."""
    import ctypes as ct

    io = ct.CDLL("/System/Library/Frameworks/IOKit.framework/IOKit")
    cf = ct.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
    utf8, signed64 = 0x08000100, 4
    ptr = ct.c_void_p
    io.IOServiceMatching.restype = ptr
    io.IORegistryEntryCreateCFProperty.restype = ptr
    cf.CFStringCreateWithCString.restype = ptr
    cf.CFDictionaryGetValue.restype = ptr
    cf.CFNumberGetValue.restype = ct.c_ubyte
    cf.CFGetTypeID.restype = ct.c_ulong
    cf.CFNumberGetTypeID.restype = ct.c_ulong
    cf.CFDictionaryGetTypeID.restype = ct.c_ulong
    cf.CFRelease.restype = None
    iterator = ct.c_uint32()
    driver = io.IOServiceMatching(b"IOBlockStorageDriver")
    if not driver or io.IOServiceGetMatchingServices(
        0, ptr(driver), ct.byref(iterator)
    ):
        return
    devices: list[int] = []
    read = written = count = ns = 0
    keys: list[ct.c_void_p] = []
    try:
        for text in (
            b"Statistics",
            b"Bytes (Read)",
            b"Bytes (Write)",
            b"Operations (Read)",
            b"Operations (Write)",
            b"Total Time (Read)",
            b"Total Time (Write)",
        ):
            raw = cf.CFStringCreateWithCString(None, text, utf8)
            if not raw:
                return
            keys.append(ptr(raw))
        while service := io.IOIteratorNext(iterator):
            try:
                number = ct.c_uint64()
                if io.IORegistryEntryGetRegistryEntryID(service, ct.byref(number)):
                    continue
                stats = io.IORegistryEntryCreateCFProperty(service, keys[0], None, 0)
                if not stats:
                    continue
                try:
                    if cf.CFGetTypeID(ptr(stats)) != cf.CFDictionaryGetTypeID():
                        continue
                    values: list[int] = []
                    for key in keys[1:]:
                        value = cf.CFDictionaryGetValue(ptr(stats), key)
                        if (
                            not value
                            or cf.CFGetTypeID(ptr(value)) != cf.CFNumberGetTypeID()
                        ):
                            break
                        n = ct.c_int64()
                        if (
                            not cf.CFNumberGetValue(ptr(value), signed64, ct.byref(n))
                            or n.value < 0
                        ):
                            break
                        values.append(n.value)
                    if len(values) != len(keys) - 1:
                        continue
                    devices.append(number.value)
                    read += values[0]
                    written += values[1]
                    count += values[2] + values[3]
                    ns += values[4] + values[5]
                finally:
                    cf.CFRelease(ptr(stats))
            finally:
                io.IOObjectRelease(service)
    finally:
        io.IOObjectRelease(iterator)
        for key in keys:
            cf.CFRelease(key)
    if devices:
        ticks["device"] = sorted(devices)
        ticks["disk"] = [read, written, count, ns / 1_000_000]


_HOST_CPU_LOAD_INFO: Final = 3
_HOST_VM_INFO: Final = 2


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
        data = (ct.c_uint32 * 15)()
        count = ct.c_uint32(4)
        if (
            not lib.host_statistics(port, _HOST_CPU_LOAD_INFO, data, ct.byref(count))
            and count.value == 4
        ):
            ticks["cpu"] = [sum(data[:4]), data[2]]
        count.value = len(data)
        if (
            not lib.host_statistics(port, _HOST_VM_INFO, data, ct.byref(count))
            and count.value >= 3
        ):
            # Speculative pages are in the free ones already: https://github.com/apple-oss-distributions/xnu/blob/main/osfmk/mach/vm_statistics.h
            row["memory_free_gb"] = round(
                (data[0] + data[2]) * os.sysconf("SC_PAGE_SIZE") / _GIB, 2
            )
    finally:
        lib.mach_port_deallocate(ct.c_uint32.in_dll(lib, "mach_task_self_"), port)


def _space(space: os.statvfs_result) -> Row:
    return {
        "disk_free_gb": round(space.f_bavail * space.f_frsize / _GIB, 2),
        "disk_total_gb": round(space.f_blocks * space.f_frsize / _GIB, 2),
    }


def _read(home: Path) -> Row:
    row: Row = {"cores": os.cpu_count() or 1, "at": time.time()}
    ticks: Row = {"clock": time.monotonic()}
    with suppress(OSError):
        row["load"] = round(os.getloadavg()[0], 2)
    with suppress(OSError):
        row.update(_space(os.statvfs(home)))
    if sys.platform == "darwin":
        row["disk_wait_supported"] = False
        with suppress(*_MISSING, AttributeError):
            _mac(row, ticks)
        with suppress(*_MISSING, AttributeError):
            _mac_io(ticks)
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
    clock = old.get("clock")
    if type(clock) not in (int, float):
        return
    dt = new["clock"] - clock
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


def backing_space(volume: Path) -> os.statvfs_result | None:
    """Check and measure the same open mount, never the directory left when it is unmounted."""
    with suppress(OSError, HarnessError):
        with _directories.directory(volume) as fd:
            here, parent = os.fstat(fd), os.stat("..", dir_fd=fd)
            if here.st_dev != parent.st_dev or os.path.samestat(here, parent):
                space = os.fstatvfs(fd)
                if os.path.samestat(here, volume.lstat()):
                    return space
    return None


def _report(config: paths.HarnessPaths, sample: Row) -> Row:
    """Recheck the backing volume even with a cached guest reading. Either can run out first. It says an error in the settings
    itself, because the run manager may not be there to do it."""
    row: Row = dict(sample["row"])
    try:
        volume, limits = host.machine_settings(config)
    except HarnessError as error:
        row.pop("disk_free_gb", None)
        row.pop("disk_total_gb", None)
        return row | {"host_error": error.code, "cutoff_error": str(error)}
    if volume is not None:
        row["disk_backed"] = True
        space = backing_space(volume)
        backing = _space(space) if space is not None else {}
        if not backing or type(row.get("disk_free_gb")) not in (int, float):
            row.pop("disk_free_gb", None)
            row.pop("disk_total_gb", None)
        elif backing["disk_free_gb"] < row["disk_free_gb"]:
            row.update(backing)
    return row | limits


def received(view: Row, now: float) -> Row:
    """Put a direct reply on our clock before caching it. Keep the age of each reading, even on a reused connection."""
    sent = view.pop("sent_at", None)
    if type(sent) in (int, float) and 0 < sent < 1e11:
        for part, key in (("host", "at"), ("t3", "t3_at")):
            source = view.get(part, {})
            if type(source) is not dict:
                continue
            at = cast(Row, source).get(key, 0)
            if type(at) in (int, float) and 0 < at < 1e11:
                source[key] = now - (sent - at)
    return view


def cached(config: paths.HarnessPaths) -> Row:
    """The latest measurement for the ordinary exchange. No cold-start delay or extra probe."""
    if sample := _last(config.state):
        return _report(config, sample)
    return {}


def report(config: paths.HarnessPaths) -> Row:
    """At a cold start only, take two readings for the explicit command. The listener never waits."""
    sample = _last(config.state)
    if not sample or "cpu_pct" not in sample["row"]:
        before = _read(config.home)
        time.sleep(0.2)
        sample = _read(config.home)
        _rates(before, sample)
    return _report(config, sample)
