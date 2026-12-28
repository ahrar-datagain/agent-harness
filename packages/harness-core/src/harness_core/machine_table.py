"""One capacity reading per receiver, independent of the names by which jobs may be sent there."""

import math
import re
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Final, cast

from harness_core import listener_cost, machine_sample, paths

type Row = dict[str, Any]
type View = Mapping[str, Any]

STATES: Final = ("empty", "partly", "full", "away")
AGENT_BASIS: Final = "Linux Claude"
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
_FIT: Final = ("agents", "cores")
_UNREADABLE: Final = "report unreadable"


def number(value: Any, most: float = 1 << 62) -> float | None:
    if type(value) in (int, float) and 0 <= value <= most and math.isfinite(value):
        return value
    return None


def fields(value: object) -> View:
    return cast(View, value) if isinstance(value, Mapping) else {}


def reading_time(value: object, now: float) -> float:
    """Older reports lack a sender clock. Allow at most one sample interval ahead."""
    return min(now, number(value, now + machine_sample.PERIOD) or 0.0)


def current_at(sample: View, now: float) -> float:
    at = reading_time(sample.get("at"), now)
    return at if now - at < machine_sample.STALE else 0.0


def _counts(source: View, key: str) -> dict[str, int]:
    raw = fields(source.get(key))
    return {k: n for k in _FIT if type(n := raw.get(k)) is int and 0 <= n < 1 << 62}


def sample(value: object) -> Row:
    """Only measured fields and settings cross machines. A partial sample stays partial."""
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
    for key in (*_AMOUNTS, *_PERCENT, "cores"):
        if (
            n := number(source.get(key), 100 if key in _PERCENT else 1 << 62)
        ) is not None:
            out[key] = n
    cutoffs: Row = {}
    for key in _LABEL:
        pair = fields(source.get("cutoffs")).get(key, ())
        if type(pair) in (list, tuple) and len(pair) == 2:
            if all(
                number(v, 1 << 62 if key.endswith("_gb") else 100) is not None
                for v in pair
            ):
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
    return (
        view.get("obstacle") == "host_settings_invalid"
        or fields(view.get("host")).get("host_error") == "host_settings_invalid"
    )


def _runs(view: View) -> str:
    """A job can be held up even on an idle host. Only the job's own account can say."""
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
    """The tightest resource decides. Two accounts can put different limits on the same machine."""
    # Throughput cannot stand in for a missing wait measurement. Where wait
    # accounting does not exist, require both rates before reporting idle.
    rates_only = row.get("disk_wait_supported") is False and all(
        row[key] is not None for key in ("read_bps", "write_bps")
    )
    missing = next(
        (
            f"{_LABEL[k]} unknown"
            for k in _NEEDED
            if row[k] is None and not (k == "disk_wait" and rates_only)
        ),
        "",
    )
    if row["cores"] is None:
        missing = "core count unknown"
    worst = (-1, 0.0)
    reason = ""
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
    if missing:
        if worst[0] < 2:
            return 1, math.inf, missing
        return 2, math.inf, reason
    return worst[0], worst[1], reason


def activity(logins: Mapping[str, View]) -> Row:
    """Each T3 login reports its own agents. Keep distinct account limits and the busiest three across logins."""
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
        result["top"] = sorted(
            result["top"], key=lambda item: -(item.get("seconds") or 0)
        )[:3]
    return result


def _one(
    aliases: list[str],
    views: Mapping[str, View],
    now: float,
    siblings: Sequence[View] = (),
) -> tuple[float, Row]:
    # The run manager may see only a subset of the processors. Use a whole host
    # sample, never the job's allowance or the idle time on its restricted set.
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
        # Other logins on this boot constrain the room too. They confer
        # neither a route to the machine nor an answer for a silent route.
        current.extend(siblings)
    sample: View = max(
        (v["host"] for v in current), key=lambda s: s["at"], default=dict[str, Any]()
    )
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
    if row["disk_free_gb"] is None:
        # Another current login may have measured space even if the newest
        # one could not read its settings. Never mix free and total volumes.
        disk: View = max(
            (
                v["host"]
                for v in current
                if number(v["host"].get("disk_free_gb")) is not None
            ),
            key=lambda h: h["at"],
            default=dict[str, Any](),
        )
        row["disk_free_gb"] = number(disk.get("disk_free_gb"))
        row["disk_total_gb"] = number(disk.get("disk_total_gb"))
    for view in current:
        # A newer answer from another login may know only the virtual disk.
        # Keep the tighter pair, or no pair if a configured mount was missing.
        host = view["host"]
        if host.get("disk_backed") is True and row["disk_free_gb"] is not None:
            free = number(host.get("disk_free_gb"))
            if free is None or free < row["disk_free_gb"]:
                row["disk_free_gb"] = free
                row["disk_total_gb"] = (
                    number(host.get("disk_total_gb")) if free is not None else None
                )
        # Two logins can run separate T3 servers. Report the busiest current
        # main thread and largest log without counting the same server twice.
        report = fields(view.get("t3"))
        when = reading_time(report.get("t3_at"), now)
        if when and now - when <= listener_cost.T3_WINDOW:
            main = number(report.get("t3_main"), 100)
            if main is not None and (row["t3_main"] is None or main > row["t3_main"]):
                row["t3_main"] = main
        wal = number(report.get("t3_wal"))
        if wal is not None and (row["t3_wal"] is None or wal > row["t3_wal"]):
            row["t3_wal"] = wal
    if logins:
        row["activity"] = activity(logins)
    level, fraction, reason = _capacity(row, current)
    # Both alternatives must hold for the same room. Apply the tightest
    # limit across logins and keep the matching evidence with that limit.
    if row["idle_cores"] is not None and math.isfinite(fraction):
        # An active manager may deliberately withhold both estimates.
        reports = [v["host"] for v in current]
        for key in _FIT:
            if not reports or any(key not in _counts(v, "fits") for v in reports):
                continue
            source = min(reports, key=lambda h: (h["fits"][key], -h["at"]))
            row.setdefault("fits", {})[key] = (
                0 if STATES[level] == "full" else source["fits"][key]
            )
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
    """Grade each physical host once. Each login keeps its own permissions."""
    grouped: dict[tuple[str, str], list[str]] = defaultdict(list)
    for name, view in views.items():
        identity = fields(view.get("host")).get("id")
        key = (
            ("host", identity)
            if isinstance(identity, str) and identity.strip()
            else ("alias", name)
        )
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
    """Build a snapshot from the answers by alias, without granting an alias any of another's permissions."""
    if views is None:
        return []
    result = _rated(views, now, siblings=siblings)
    result.sort(
        key=lambda pair: (STATES.index(pair[1]["state"]), pair[0], pair[1]["name"])
    )
    return [row for _, row in result]


def by_destination(offers: Mapping[str, View], now: float) -> dict[str, Row]:
    """The same state for every login on a host. Keep each offer's eligibility independent."""
    views = {
        machine: {"host": offer.get("host", {}), "t3": offer}
        for machine, offer in offers.items()
    }
    result: dict[str, Row] = {}
    for fraction, row in _rated(views, now):
        rating = row | {"tightness": fraction}
        if row["state"] == "empty":
            # The table already checked these limits on every current login.
            # A burst can use up the margin before the next host sample.
            limits = [
                sample["cutoffs"]
                for name in row["aliases"]
                if current_at(sample := views[name]["host"], now)
            ]
            rating["cpu_partly"] = min(limit["cpu_pct"][0] for limit in limits)
            rating["memory_partly"] = max(
                limit["memory_free_gb"][0] for limit in limits
            )
        result.update(dict.fromkeys(row["aliases"], rating))
    return result


def public(config: paths.HarnessPaths, now: float) -> Row | None:
    """Build a project view only when the shared list was readable."""
    from harness_core import machine_share, work_graph

    views = machine_share.snapshots(config, now)
    if views is None:
        return None
    return body(
        rows(views, now),
        now,
        lambda texts: work_graph.public(texts, config=config),
    )


def _sentence(row: Row) -> str:
    """Only generated text goes on the project page. The terminal retains short labels."""
    if row["state"] == "away":
        if row.get("reason") == _UNREADABLE:
            return "This machine's report could not be read."
        return "No current report has arrived from this machine."
    reason = row.get("reason", "")
    for field, label in _LABEL.items():
        value = row.get(field)
        if value is None or not reason.startswith(f"{label} {value:g}"):
            continue
        if field in ("cpu_wait", "disk_wait", "memory_wait"):
            what = {
                "cpu_wait": "the processor",
                "memory_wait": "memory",
                "disk_wait": "the disk",
            }[field]
            seconds = round(value * 0.6)
            duration = (
                "less than a second"
                if not seconds and value
                else "about one second"
                if seconds == 1
                else f"about {seconds} seconds"
            )
            if not value:
                return f"No work waited for {what} in the last minute."
            return f"Work waited for {what} for {duration} in the last minute."
        if field == "cpu_pct":
            return f"The processors were busy {value:g}% of the time."
        if field == "t3_main":
            return f"The main T3 thread used {value:g}% of one processor."
        what = "memory" if field == "memory_free_gb" else "disk space"
        return f"This machine has {value:g} GiB of free {what}."
    if "limits" in reason or "threshold" in reason:
        return "The machine could not report valid capacity limits."
    return (
        "The machine could not report all the measurements needed to estimate capacity."
    )


def body(
    table: Sequence[Row], now: float, clean: Callable[[list[str]], dict[str, str]]
) -> Row:
    from harness_core import machines, neighbours_list

    # Before its first contact a machine may only know its own hostname.
    # Prefer a configured alias and keep raw hostnames off the project page.
    taken = {name for row in table for name in row.get("aliases", (row["name"],))}

    def label(row: Row) -> str:
        for alias in row.get("aliases", (row["name"],)):
            if machines.NAME.fullmatch(alias):
                return alias
        code = f"host-{neighbours_list.digest(row['name'])}"
        while code in taken:
            code = f"host-{neighbours_list.digest(code)}"
        taken.add(code)
        return code

    def title(name: str) -> str:
        # Free text may include a local folder, network address, account or conversation.
        return (
            ""
            if re.search(r"[/\\@]|\b(?:mcp:|thread:|(?:\d+\.){3}\d+\b)|\w+:\w*:", name)
            else name
        )

    reasons = [_sentence(row) for row in table]
    safe = clean(
        reasons
        + [
            title(run.get("name", ""))
            for row in table
            for run in row.get("activity", {}).get("runs", ())
        ]
    )
    out: list[Row] = []
    for row, reason in zip(table, reasons, strict=True):
        name = label(row)
        item: Row = {"id": name, "name": name, "state": row["state"]}
        if why := safe.get(reason):
            item["reason"] = why
        if row["state"] != "away" and (fit := _counts(row, "fits")):
            item["fits"] = fit
            if "agents" in fit:
                item["agent_basis"] = AGENT_BASIS
        if row.get("at"):
            item["at"] = int(row["at"])
        for group, pairs in (
            (
                "cpu",
                (
                    ("cores", "cores"),
                    ("idle", "idle_cores"),
                    ("load", "load"),
                    ("pressure", "cpu_wait"),
                ),
            ),
            (
                "memory",
                (
                    ("free_gb", "memory_free_gb"),
                    ("total_gb", "memory_total_gb"),
                    ("pressure", "memory_wait"),
                ),
            ),
            (
                "disk",
                (
                    ("free_gb", "disk_free_gb"),
                    ("total_gb", "disk_total_gb"),
                    ("pressure", "disk_wait"),
                    ("latency_ms", "latency_ms"),
                    ("read_bps", "read_bps"),
                    ("write_bps", "write_bps"),
                ),
            ),
        ):
            values = {k: row[v] for k, v in pairs if row.get(v) is not None}
            if values:
                item[group] = values
        activity = row.get("activity", {})
        for section in ("agents", "requested"):
            if section in activity:
                item[section] = {p.lower(): n for p, n in activity[section].items()}
        if "runs" in activity:
            runs: list[Row] = []
            for run in activity["runs"]:
                result: Row = {}
                if (seconds := run.get("seconds")) is not None:
                    result["seconds"] = int(seconds)
                if text := safe.get(title(run.get("name", ""))):
                    result["name"] = text
                if result:
                    runs.append(result)
            item["runs"] = runs
        out.append(item)
    return {"format": 1, "made": int(now), "machines": out}
