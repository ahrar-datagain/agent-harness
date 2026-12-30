import math
import re
from collections import defaultdict
from collections.abc import Mapping, Sequence
from typing import Any, Final, cast

from harness_core import listener_cost, machine_sample

type Row = dict[str, Any]
type View = Mapping[str, Any]

STATES: Final = ("empty", "partly", "full", "away")
AGENT_BASIS: Final = "Linux Claude"
_PERCENT: Final = ("cpu_pct", "cpu_wait", "memory_wait", "disk_wait")
_AMOUNTS: Final = (
    "idle_cores",
    "load",
    "memory_free_gb",
    "memory_total_gb",
    "disk_free_gb",
    "disk_total_gb",
    "read_bps",
    "write_bps",
    "latency_ms",
    "receive_bps",
    "send_bps",
)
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
_FIT: Final = ("agents", "cores")
_UNREADABLE: Final = "report unreadable"


def number(value: Any, most: float = 1 << 62) -> float | None:
    if type(value) in (int, float) and 0 <= value <= most and math.isfinite(value):
        return value
    return None


def fields(value: object) -> View:
    return cast(View, value) if isinstance(value, Mapping) else {}


def reading_time(value: object, now: float) -> float:
    return min(now, number(value, now + machine_sample.PERIOD) or 0.0)


def current_at(sample: View, now: float) -> float:
    at = reading_time(sample.get("at"), now)
    return at if now - at < machine_sample.STALE else 0.0


def physical(value: object, now: float) -> Row:
    data = cast(list[object], value) if isinstance(value, list) else []
    if len(data) != 5:
        return {}
    cpu, free, active, total, stamp = number(data[0], 100), number(data[1]), data[2], number(data[3]), data[4]
    if cpu is None or free is None or not total or free > total or type(active) is not int or active < 0:
        return {}
    at = reading_time(stamp, now)
    if not at or now - at >= machine_sample.STALE:
        return {}
    return {"at": at, "cpu_pct": cpu, "memory_free_gb": free, "memory_total_gb": total, "running": active}


def _counts(source: View, key: str) -> dict[str, int]:
    raw = fields(source.get(key))
    return {k: n for k in _FIT if type(n := raw.get(k)) is int and 0 <= n < 1 << 62}


def sample(value: object) -> Row:
    source = fields(value)
    if not (at := number(source.get("at"), 1e11)):
        return {}
    out: Row = {"at": at}
    identity = source.get("id")
    if isinstance(identity, str) and re.fullmatch(r"[a-f0-9]{32}", identity):
        out["id"] = identity
    if source.get("disk_wait_supported") is False:
        out["disk_wait_supported"] = False
    if source.get("disk_backed") is True:
        out["disk_backed"] = True
        if source.get("windows_host") is True:
            out["windows_host"] = True
    for key in (*_AMOUNTS, *_PERCENT, "cores"):
        if (n := number(source.get(key), 100 if key in _PERCENT else 1 << 62)) is not None:
            out[key] = n
    cutoffs: Row = {}
    for key in _LABEL:
        pair = fields(source.get("cutoffs")).get(key, ())
        if type(pair) in (list, tuple) and len(pair) == 2:
            if all(number(v, 1 << 62 if key.endswith("_gb") else 100) is not None for v in pair):
                cutoffs[key] = list(pair)
    out["cutoffs"] = cutoffs
    if source.get("cutoff_error"):
        out["cutoff_error"] = "invalid machine thresholds"
    if fit := _counts(source, "fits"):
        out["fits"] = fit
        if seen := _counts(source, "intervals"):
            out["intervals"] = seen
    return out


def _invalid_host(view: View) -> bool:
    return view.get("obstacle") == "host_settings_invalid" or fields(view.get("host")).get("host_error") == "host_settings_invalid"


def _runs(view: View) -> str:
    if view.get("obstacle") == "observation_only":
        return "view only"
    if _invalid_host(view):
        return "invalid host.toml"
    if "not_set" in view or view.get("obstacle") == "room_not_set":
        return "unset"
    if view.get("obstacle") == "room_no_manager":
        return "no manager"
    if view.get("obstacle") == "room_settings_invalid":
        return "invalid [room]"
    status = [str(len(view["runs"]))] if "runs" in view else []
    if waiting := view.get("waiting"):
        status.append(f"({len(waiting)} waiting)")
    if view.get("paused"):
        status.append("paused")
    elif view.get("blocked") or view.get("obstacle") and not waiting:
        status.append("blocked")
    return " ".join(status) or "?"


def _capacity(row: Row, current: Sequence[View]) -> tuple[int, float, str]:
    rates_only = row.get("disk_wait_supported") is False and all(row[key] is not None for key in ("read_bps", "write_bps"))
    missing = next(
        (f"{_LABEL[k]} unknown" for k in _NEEDED if row[k] is None and not (k == "disk_wait" and rates_only)),
        "",
    )
    if row["cores"] is None:
        missing = "core count unknown"
    for kind in ("memory", "disk"):
        free, total = row[f"{kind}_free_gb"], row[f"{kind}_total_gb"]
        if free is not None and (not total or free > total):
            missing = f"{kind} capacity unknown"
    worst = (-1, 0.0)
    reason = ""
    for key in ("cpu_pct", "t3_main"):
        value = row[key]
        if value is not None and value >= machine_sample.FULL_PERCENT:
            return 2, value / machine_sample.FULL_PERCENT, f"{_LABEL[key]} {value:g}%"
    for kind in ("memory", "disk"):
        free, total = row[f"{kind}_free_gb"], row[f"{kind}_total_gb"]
        if free is not None and total and machine_sample.remaining(free, total) <= 0:
            return 2, 1 - free / total, f"{_LABEL[kind + '_free_gb']} {free:g} of {total:g} GiB free"
    for view in current:
        sample = view["host"]
        limits = fields(sample.get("cutoffs"))
        if _invalid_host(view):
            missing = "limits unknown"
        elif error := sample.get("cutoff_error"):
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
            part, full = map(number, pair)
            free = key.endswith("_gb")
            if part is None or full is None or (part <= full if free else part >= full):
                missing = f"{label} limits invalid"
                continue
            if free:
                level = int(value < part) + int(value < full)
            elif key in ("cpu_pct", "t3_main"):
                level = int(value >= part) + int(value >= full)
            else:
                level = int(value > part) + int(value > full)
            if level:
                fraction = (value - part) / (full - part)
            else:
                fraction = part / value if free else value / part if part else 0.0
            if (level, fraction) > worst:
                worst = level, fraction
                unit = " GiB free" if free else "%"
                reason = f"{label} {value:g}{unit}"
    if missing:
        if worst[0] < 2:
            return 1, math.inf, missing
        return 2, math.inf, reason
    return worst[0], worst[1], reason


def activity(logins: Mapping[str, View]) -> Row:
    result: Row = {}
    for section in ("agents", "requested"):
        if logins and all(section in info for info in logins.values()):
            counts: dict[str, int] = {}
            for info in logins.values():
                for provider, count in info[section].items():
                    counts[provider] = counts.get(provider, 0) + count
            result[section] = counts
    for name, info in logins.items():
        for key in ("runs", "top"):
            if key in info:
                result.setdefault(key, []).extend(info[key])
        if "providers" in info:
            providers = result.setdefault("providers", {})
            for provider, report in info["providers"].items():
                label = provider if len(logins) == 1 else f"{provider} ({name})"
                providers[label] = report
    if "top" in result:
        result["top"] = sorted(result["top"], key=lambda item: -(item.get("seconds") or 0))[:3]
    return result


def _one(
    aliases: list[str],
    views: Mapping[str, View],
    now: float,
    siblings: Sequence[View] = (),
) -> tuple[float, Row]:
    current: list[View] = []
    statuses: list[str] = []
    logins: dict[str, View] = {}
    last = 0.0
    for name in aliases:
        view = views[name]
        at = reading_time(fields(view.get("host")).get("at"), now)
        last = max(last, at)
        if at and now - at < machine_sample.STALE:
            current.append(view)
            statuses.append(_runs(view))
            if "activity" in view:
                logins[name] = fields(view["activity"])
        else:
            statuses.append("?")
    if current:
        current.extend(v for v in siblings if current_at(v["host"], now))
    sample: View = max(current, key=lambda v: ("activity" in v or bool(v.get("t3")), v["host"]["at"]), default={"host": dict[str, Any]()})["host"]
    cores = sample.get("cores")
    row: Row = {
        "name": aliases[0],
        "aliases": aliases,
        "at": reading_time(sample.get("at"), now) or last or None,
        "cores": cores if type(cores) is int and cores > 0 else None,
        **{key: number(sample.get(key), 100) for key in _PERCENT},
        **{key: number(sample.get(key)) for key in _AMOUNTS},
        "t3_main": None,
        "t3_wal": None,
        "runs": "/".join(statuses),
    }
    if not current:
        reason = f"last heard {int(now - last)}s ago" if last else "no current report"
        if any(views[name].get("report_unreadable") for name in aliases):
            reason = _UNREADABLE
        return 0.0, row | {"state": "away", "reason": reason}

    if sample.get("disk_wait_supported") is False:
        row["disk_wait_supported"] = False
    sources: list[View] = [v["host"] for v in current]
    native = [physical(t3["physical"], now) for view in current if "physical" in (t3 := fields(view.get("t3")))]
    if native or any(h.get("windows_host") for h in sources):
        latest = max(native, key=lambda v: v.get("at", 0), default=dict[str, Any]())
        if not latest:
            return 0.0, row | {"state": "away", "reason": "no current Windows measurement"}
        sources.append(latest)
    if row["cpu_pct"] is not None:
        row["cpu_pct"] = max(number(h.get("cpu_pct"), 100) or 0 for h in sources)
        if row["idle_cores"] is not None and row["cores"]:
            row["idle_cores"] = min(row["idle_cores"], round(row["cores"] * (1 - row["cpu_pct"] / 100), 2))
    for kind in ("memory", "disk"):
        free_key, total_key = f"{kind}_free_gb", f"{kind}_total_gb"
        floors = [fields(h.get("cutoffs")).get(free_key, ()) for h in sources]
        floor = max((number(pair[1]) or 0 for pair in floors if type(pair) in (list, tuple) and len(pair) == 2), default=0)
        pairs = [(free, total) for h in sources if (free := number(h.get(free_key))) is not None and (total := number(h.get(total_key)))]
        if pairs:
            row[free_key], row[total_key] = min(pairs, key=lambda pair: machine_sample.remaining(*pair, floor))
    for view in current:
        host = view["host"]
        if host.get("disk_backed") is True and number(host.get("disk_free_gb")) is None:
            row["disk_free_gb"] = row["disk_total_gb"] = None
        report = fields(view.get("t3"))
        when = reading_time(report.get("t3_at"), now)
        if when and now - when <= listener_cost.T3_WINDOW:
            main = number(report.get("t3_main"), 100)
            if main is not None and (row["t3_main"] is None or main > row["t3_main"]):
                row["t3_main"] = main
        wal = number(report.get("t3_wal"))
        if wal is not None and (row["t3_wal"] is None or wal > row["t3_wal"]):
            row["t3_wal"] = wal
    if row["t3_main"] is None and any("t3_main" in fields(v.get("t3")) for v in current):
        return 0.0, row | {"state": "away", "reason": "no current T3 measurement"}
    if logins:
        row["activity"] = activity(logins)
    level, fraction, reason = _capacity(row, current)
    if row["idle_cores"] is not None and math.isfinite(fraction):
        reports = [v["host"] for v in current]
        for key in _FIT:
            if not reports or any(key not in _counts(v, "fits") for v in reports):
                continue
            source = min(reports, key=lambda h: (h["fits"][key], -h["at"]))
            row.setdefault("fits", {})[key] = 0 if STATES[level] == "full" else source["fits"][key]
            if key == "agents":
                row["agent_basis"] = AGENT_BASIS
            if key in (intervals := _counts(source, "intervals")):
                row.setdefault("intervals", {})[key] = intervals[key]
    return fraction, row | {"state": STATES[level], "reason": reason}


def _rated(
    views: Mapping[str, View],
    now: float,
    *,
    siblings: Mapping[str, Sequence[View]] | None = None,
) -> list[tuple[float, Row]]:
    grouped: dict[tuple[str, str], list[str]] = defaultdict(list)
    for name, view in views.items():
        identity = fields(view.get("host")).get("id")
        key = ("host", identity) if isinstance(identity, str) and identity.strip() else ("alias", name)
        grouped[key].append(name)
    return [
        _one(
            sorted(names),
            views,
            now,
            siblings.get(key, ()) if siblings and kind == "host" else (),
        )
        for (kind, key), names in grouped.items()
    ]


def rows(
    views: Mapping[str, View] | None,
    now: float,
    *,
    siblings: Mapping[str, Sequence[View]] | None = None,
) -> list[Row]:
    if views is None:
        return []
    result = _rated(views, now, siblings=siblings)
    result.sort(key=lambda pair: (STATES.index(pair[1]["state"]), pair[0], pair[1]["name"]))
    return [row for _, row in result]


def by_destination(offers: Mapping[str, View], now: float) -> dict[str, Row]:
    views = {machine: {"host": offer.get("host", {}), "t3": offer} for machine, offer in offers.items()}
    result: dict[str, Row] = {}
    for fraction, row in _rated(views, now):
        rating = row | {"tightness": fraction, "host_id": fields(views[row["name"]]["host"]).get("id")}
        if row["state"] in ("empty", "partly") and math.isfinite(fraction):
            limits = [sample["cutoffs"] for name in row["aliases"] if current_at(sample := views[name]["host"], now)]
            rating["cpu_limit"] = min(machine_sample.FULL_PERCENT, *(limit["cpu_pct"][1] for limit in limits))
            for kind in ("memory", "disk"):
                free = row[f"{kind}_free_gb"]
                total = row[f"{kind}_total_gb"]
                if total and free is not None and free <= total:
                    rating[f"{kind}_room"] = machine_sample.remaining(free, total, max(limit[f"{kind}_free_gb"][1] for limit in limits))
            rating["cpu_partly"] = min(limit["cpu_pct"][0] for limit in limits)
            rating["memory_partly"] = max(limit["memory_free_gb"][0] for limit in limits)
        result.update(dict.fromkeys(row["aliases"], rating))
    return result
