"""One capacity reading per receiver, independent of the names by which jobs may be sent there."""

import math
from collections import defaultdict
from collections.abc import Mapping, Sequence
from typing import Any, Final, cast

from harness_core import listener_cost, machine_sample

type Row = dict[str, Any]
type View = Mapping[str, Any]

STATES: Final = ("empty", "partly", "full", "away")
_PERCENT: Final = ("cpu_pct", "cpu_wait", "memory_wait", "disk_wait")
_AMOUNTS: Final = (
    "idle_cores", "load", "memory_free_gb", "memory_total_gb", "disk_free_gb",
    "disk_total_gb", "read_bps", "write_bps", "latency_ms", "receive_bps", "send_bps",
)  # fmt: skip
_LABEL: Final = {
    "cpu_pct": "CPU",
    "memory_free_gb": "RAM",
    "disk_free_gb": "disk",
    "disk_wait": "I/O",
    "t3_main": "T3",
    "cpu_wait": "CPU wait",
    "memory_wait": "RAM wait",
}
_NEEDED: Final = ("cpu_pct", "memory_free_gb", "disk_free_gb", "disk_wait")


def _number(value: Any, most: float = math.inf) -> float | None:
    if type(value) in (int, float) and 0 <= value <= most and math.isfinite(value):
        return value
    return None


def _fields(value: object) -> View:
    return cast(View, value) if isinstance(value, Mapping) else {}


def _runs(view: View) -> str:
    """A job can be held up even on an idle host. Only the job's own account can say."""
    if view.get("paused"):
        return "paused"
    if "not_set" in view or view.get("obstacle") == "room_not_set":
        return "unset"
    if view.get("obstacle") == "room_no_manager":
        return "no manager"
    if view.get("waiting"):
        return "queued"
    if view.get("blocked") or view.get("obstacle"):
        return "blocked"
    if "runs" in view:
        return str(len(view["runs"]))
    return "?"


def _capacity(row: Row, current: Sequence[View]) -> tuple[int, float, str]:
    """The tightest resource decides. Two accounts can put different limits on the same machine."""
    missing = next((f"{_LABEL[k]} unknown" for k in _NEEDED if row[k] is None), "")
    if row["cores"] is None:
        missing = "core count unknown"
    worst = (-1, 0.0)
    reason = ""
    for view in current:
        sample = view["host"]
        limits = _fields(sample.get("cutoffs"))
        if error := sample.get("cutoff_error"):
            missing = error
        for key, label in _LABEL.items():
            value = row[key]
            if value is None:
                continue
            pair = limits.get(key, ())
            if type(pair) not in (list, tuple) or len(pair) != 2:
                if (key in _NEEDED or key in limits) and not missing:
                    missing = f"{label} limits unknown"
                continue
            part, full = map(_number, pair)
            # Free space falls as a machine fills. A reserve is still met at
            # equality, as are the existing limits on waits and the T3 thread.
            free = key.endswith("_gb")
            if part is None or full is None or (part <= full if free else part >= full):
                missing = f"{label} limits invalid"
                continue
            if free:
                level = int(value < part) + int(value < full)
            elif key == "cpu_pct":
                level = int(value >= part) + int(value >= full)
            else:
                level = int(value > part) + int(value > full)
            # Within a state prefer the machine furthest from the next cutoff.
            if level:
                fraction = (value - part) / (full - part)
            else:
                fraction = part / value if free else value / part if part else 0.0
            if (level, fraction) > worst:
                worst = level, fraction
                unit = " GiB free" if free else "%"
                reason = f"{label} {value:g}{unit}"
    if missing and worst[0] < 2:
        return 1, math.inf, missing
    return worst[0], worst[1], reason


def _one(
    aliases: list[str], views: Mapping[str, View], now: float
) -> tuple[float, Row]:
    # The run manager may see only a subset of the processors. Use a whole host
    # sample, never the job's allowance or the idle time on its restricted set.
    current: list[View] = []
    last = 0.0
    for name in aliases:
        view = views[name]
        at = _number(_fields(view.get("host")).get("at"), now)
        if at:
            last = max(last, at)
            if now - at < machine_sample.STALE:
                current.append(view)
    sample: View = max(
        (v["host"] for v in current), key=lambda s: s["at"], default=dict[str, Any]()
    )
    cores = sample.get("cores")
    row: Row = {
        "name": aliases[0],
        "aliases": aliases,
        "at": last or None,
        "cores": cores if type(cores) is int and cores > 0 else None,
        **{key: _number(sample.get(key), 100) for key in _PERCENT},
        **{key: _number(sample.get(key)) for key in _AMOUNTS},
        "t3_main": None,
        "t3_wal": None,
        "runs": "?",
    }
    if not current:
        reason = f"last heard {int(now - last)}s ago" if last else "no current report"
        return 0.0, row | {"state": "away", "reason": reason}

    # Two logins can run separate T3 servers. Report the busiest current main
    # thread and largest log, without counting the same server twice.
    statuses = set[str]()
    for view in current:
        statuses.add(_runs(view))
        report = _fields(view.get("t3"))
        when = _number(report.get("t3_at"), now)
        if when and now - when <= listener_cost.T3_WINDOW:
            main = _number(report.get("t3_main"), 100)
            if main is not None and (row["t3_main"] is None or main > row["t3_main"]):
                row["t3_main"] = main
        wal = _number(report.get("t3_wal"))
        if wal is not None and (row["t3_wal"] is None or wal > row["t3_wal"]):
            row["t3_wal"] = wal
    row["runs"] = "/".join(sorted(statuses))
    level, fraction, reason = _capacity(row, current)
    return fraction, row | {"state": STATES[level], "reason": reason}


def rows(views: Mapping[str, View], now: float) -> list[Row]:
    """Build a snapshot from the answers by alias, without granting an alias any of another's permissions."""
    grouped: dict[tuple[str, str], list[str]] = defaultdict(list)
    for name, view in views.items():
        identity = _fields(view.get("host")).get("id")
        key = (
            ("host", identity)
            if isinstance(identity, str) and identity.strip()
            else ("alias", name)
        )
        grouped[key].append(name)
    result = [_one(sorted(names), views, now) for names in grouped.values()]
    result.sort(
        key=lambda pair: (STATES.index(pair[1]["state"]), pair[0], pair[1]["name"])
    )
    return [row for _, row in result]
