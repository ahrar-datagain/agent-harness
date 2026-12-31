import json
import os
import time
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final, cast

from harness_core import files, paths
from harness_core.errors import HarnessError

type Row = dict[str, Any]

HOURS: Final = 48
HOUR_S: Final = 3600


def folder(state: Path) -> Path:
    return state / "listener"


T3_BUSY: Final = 85
T3_WINDOW: Final = 180
T3_PUBLISH_S: Final = 60
WAL_MB: Final = 256
_READS: Final = 123, 127


def _thread() -> tuple[str, float]:
    runtime = paths.t3_home() / "userdata/server-runtime.json"
    pid = json.loads(runtime.read_bytes())["pid"]
    if type(pid) is not int or pid <= 0:
        raise ValueError("missing T3 pid")
    proc = Path("/proc") / str(pid)
    cmd = (proc / "cmdline").read_bytes().removesuffix(b"\0").split(b"\0")
    bootstrap = len(cmd) == 3 and cmd[1] == b"--bootstrap-fd" and cmd[2].isdigit()
    if Path(os.fsdecode(cmd[0])).name != "t3" or not (bootstrap or b"serve" in cmd):
        raise ValueError("not the T3 server")
    row = (proc / "task" / str(pid) / "stat").read_bytes().rpartition(b")")[2].split()
    return f"{pid}:{int(row[19])}", (int(row[11]) + int(row[12])) / os.sysconf("SC_CLK_TCK")


def used_ms(pid: int) -> float:
    try:
        row = Path(f"/proc/{pid}/stat").read_bytes().rpartition(b")")[2].split()
    except OSError:
        return 0.0
    return sum(map(int, row[11:15])) * 1000 / os.sysconf("SC_CLK_TCK")


def t3_sample(state: Path) -> Row:
    with suppress(OSError, HarnessError, ValueError):
        data = files.read_state(folder(state) / "t3.json", default={})
        if isinstance(data, dict):
            return cast(Row, data)
    return {}


def measured(old: Row) -> Row:
    try:
        identity, seconds = _thread()
    except OSError, ValueError, TypeError, LookupError:
        return {}
    now = time.monotonic()
    points: list[list[float]] = []
    with suppress(TypeError, ValueError, LookupError):
        if old.get("id") == identity and 0 < now - old["ticks"][-1][0] <= 120:
            points = [[at, used] for at, used in old["ticks"] if 0 < now - at <= T3_WINDOW and 0 <= used <= seconds]
    points.append([now, seconds])
    result: Row = {"id": identity, "ticks": points, "at": time.time()}
    elapsed = now - points[0][0]
    if elapsed >= 120:
        result["main"] = min(100.0, 100 * (seconds - points[0][1]) / elapsed)
    return result


def locked(proc: Path, shared: int) -> set[int]:
    found = set[int]()
    for line in (proc / "locks").read_text().splitlines():
        # `7: POSIX  ADVISORY  READ 4711 fd:01:131 124 125`: https://man7.org/linux/man-pages/man5/proc_locks.5.html
        words = line.split()
        if len(words) != 8 or words[3] != "READ" or not words[5].endswith(f":{shared}"):
            continue
        if int(words[6]) <= _READS[1] and int(words[7].replace("EOF", "999")) >= _READS[0]:
            found.add(int(words[4]))
    return found


def _still_reading(seen: Row) -> list[tuple[float, str, int]]:
    proc = Path("/proc")
    shared = paths.t3_home() / "userdata/statev2.sqlite-shm"
    held = locked(proc, shared.stat().st_ino)
    active: list[tuple[float, str, int]] = []
    for key, (since, name, pid) in seen.items():
        if pid not in held:
            continue
        with suppress(OSError, ValueError, IndexError):
            fields = (proc / str(pid) / "stat").read_bytes().rpartition(b")")[2].split()
            if key == f"{pid}:{int(fields[19])}":
                active.append((since, name, pid))
    return active


def pressure(state: Path, *, readers: bool = False) -> Row:
    sample = t3_sample(state)
    reply: Row = {}
    current = False
    with suppress(OSError, ValueError, TypeError, LookupError):
        current = 0 <= time.time() - sample["at"] <= 120 and sample["id"] == _thread()[0]
        if current and 0 <= sample["main"] <= 100:
            reply.update(t3_main=sample["main"], t3_at=sample["at"])
    with suppress(OSError, ValueError, TypeError, LookupError, AttributeError):
        size = (paths.t3_home() / "userdata/statev2.sqlite-wal").stat().st_size
        reply["t3_wal"] = size
        if current and readers and size > WAL_MB << 20:
            seen = _still_reading(sample["readers"]) if sample.get("readers") else []
            if seen:
                first = min(row[0] for row in seen)
                reply["longest"] = [{"name": name, "pid": pid, "since": since} for since, name, pid in seen if since == first]
                reply["observed"] = sample["at"]
    return reply


@dataclass
class Costs:
    file: Path
    hours: dict[str, Row] = field(default_factory=dict[str, Row])
    changed: bool = False
    own: float = field(default_factory=time.process_time)

    def load(self) -> None:
        with suppress(OSError, HarnessError):
            said = files.read_state(self.file, default={})
            if isinstance(said, dict) and isinstance(rows := said.get("hours"), dict):
                self.hours = cast(dict[str, Row], rows)

    def hour(self) -> Row:
        self.changed = True
        new: Row = {"steps": 0, "ms": 0.0, "waited": 0.0, "late": 0, "parts": {}}
        return self.hours.setdefault(time.strftime("%Y-%m-%dT%H"), new)

    def part(self, name: str, ms: float, late: bool) -> None:
        row = self.hour()["parts"].setdefault(name, [0, 0.0, 0])
        row[0] += 1
        row[1] = round(row[1] + ms, 2)
        row[2] += late

    def cut(self, at: str, timing: Row | None = None) -> None:
        hour = self.hour()
        cuts = hour.setdefault("cut", {})
        cuts[at] = cuts.get(at, 0) + 1
        if timing is None:
            return
        totals = hour.setdefault("cut_time", {}).setdefault(timing["reason"], {"count": 0, "ms": 0.0, "last": {}, "parts": {}})
        totals["count"] += 1
        totals["ms"] = round(totals["ms"] + timing["ms"], 3)
        last = timing["last"]
        totals["last"][last] = totals["last"].get(last, 0) + 1
        for name, ms in timing["parts"].items():
            part = totals["parts"].setdefault(name, [0, 0.0])
            part[0] += 1
            part[1] = round(part[1] + ms, 3)

    def save(self) -> None:
        now = time.process_time()
        if not self.changed:
            return
        self.hour()["ms"] += (now - self.own) * 1000
        self.own = now
        self.hours = dict(sorted(self.hours.items())[-HOURS:])
        self.changed = False
        files.atomic_write(self.file, json.dumps({"hours": self.hours}).encode())


def cost(state: Path) -> dict[str, Row]:
    costs = Costs(folder(state) / "costs.json")
    costs.load()
    return costs.hours


def looks(row: Row) -> tuple[int, dict[str, int]]:
    cuts = row.get("cut", {})
    return row["parts"].get("notices", [0])[0] + cuts.get("messages", 0), cuts


_CUTS: Final = {
    "completed": "used up the budget after a check finished",
    "skipped": "used up the budget after a check was skipped for space",
    "failed": "used up the budget after a check failed",
    "before": "used up the budget before any check",
    "interrupted": "interrupted during a check",
    "between": "interrupted outside a check",
    "messages": "interrupted while checking messages",
}


def cut_summary(row: Row, *, detail: bool = False) -> str:
    times: dict[str, Row] = row.get("cut_time", {})
    counts: list[str] = []
    for reason, total in times.items():
        n = total["count"]
        line = f"{n:,} {_CUTS[reason]}"
        if detail:
            last = ", ".join(f"{name or 'none'} ({many:,})" for name, many in total["last"].items())
            line += f" · {total['ms'] / n:,.2f} ms mean elapsed · last attempted {last}"
            if total["parts"]:
                parts = (f"{name} {ms / calls:,.2f} ms ({calls:,})" for name, (calls, ms) in total["parts"].items())
                line += f"\n      Mean elapsed per call · {', '.join(parts)}"
        counts.append(line)
    unknown = sum(row.get("cut", {}).values()) - sum(total["count"] for total in times.values())
    if unknown:
        counts.append(f"{unknown:,} with cause and timing unknown")
    return ("\n    " if detail else ", ").join(counts)


def per_step(rows: list[Row]) -> tuple[float, float, int]:
    steps = sum(row["steps"] for row in rows)
    each = max(steps, 1)
    return sum(row["ms"] for row in rows) / each, sum(row["waited"] for row in rows) / each, steps


def said(state: Path, last: int = 24) -> str:
    ms, waited, steps = per_step([*cost(state).values()][-last:])
    if not steps:
        return ""
    return f"Our own checks: {ms:.1f} ms of processor and {waited:.1f} ms of waiting for each step of an agent ({steps:,} steps)"
