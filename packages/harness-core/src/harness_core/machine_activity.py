"""Who works on this machine, measured command CPU, heavy runs and provider room for the lead."""

import json
import math
import re
import sqlite3
import time
from collections import Counter
from collections.abc import Mapping
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any, Final

from harness_core import (
    credential_text,
    goes_on,
    leak,
    limits_read,
    listener_cpu,
    neighbours_list,
    places,
    roster_advice,
    run_service,
    t3_runs,
    threads,
)
from harness_core.consult import normalize_provider
from harness_core.errors import HarnessError
from harness_core.late import day
from harness_core.memory.folders import Signature, signature
from harness_core.paths import HarnessPaths

type Row = dict[str, Any]

_RUNS: Final = "orchestration_v2_projection_runs"
_REQUESTS: Final = "orchestration_v2_projection_runtime_requests"
_THREADS: Final = "orchestration_v2_projection_threads"
_COLUMNS: Final[dict[str, Mapping[str, str]]] = {
    _RUNS: {
        **dict.fromkeys(
            (
                "thread_id",
                "status",
                "provider",
                "provider_instance_id",
                "payload_json",
                "requested_at",
                "completed_at",
            ),
            "TEXT",
        ),
        "ordinal": "INTEGER",
    },
    _REQUESTS: dict.fromkeys(
        ("thread_id", "status", "kind", "payload_json", "created_at"), "TEXT"
    ),
    _THREADS: {"thread_id": "TEXT", "payload_json": "TEXT"},
}
_TITLES: Final = {_THREADS: {"thread_id": "TEXT", "title": "TEXT"}}
_BY_ID: Final = f"""SELECT t.thread_id, t.title FROM json_each(?) k
                    CROSS JOIN {_THREADS} t INDEXED BY sqlite_autoindex_{_THREADS}_1
                    ON t.thread_id = k.value AND t.title <> t.thread_id"""
_INDEXES: Final = {
    _RUNS + "_recovery_idx": ("status", "thread_id"),
    _RUNS + "_thread_ordinal_idx": ("thread_id", "ordinal"),
    _REQUESTS + "_thread_status_idx": ("thread_id", "status"),
}
# Use the active index to find candidates, then the graph's turn and waiting
# rule. One thread can have many queued messages behind its current turn.
_ACTIVE: Final = f"""
    WITH candidates AS (
        SELECT DISTINCT thread_id FROM {_RUNS} INDEXED BY {_RUNS}_recovery_idx
        WHERE status IN ('queued', 'preparing', 'starting', 'running', 'waiting'))
    SELECT coalesce(nullif(r.provider, ''), nullif(r.provider_instance_id, ''),
             CASE WHEN json_valid(r.payload_json) THEN coalesce(
                 json_extract(r.payload_json, '$.providerInstanceId'),
                 json_extract(r.payload_json, '$.modelSelection.instanceId')) END),
           {threads.CURRENT_STATE}, count(r.thread_id)
      FROM candidates o CROSS JOIN {threads.CURRENT_TURN}
     CROSS JOIN {_THREADS} t INDEXED BY sqlite_autoindex_{_THREADS}_1 ON t.thread_id = o.thread_id
     WHERE (r.status = 'running' OR r.status IN ('queued', 'preparing', 'starting') AND {threads.asked("r")} > ?)
       AND {threads.OPEN_THREAD} AND NOT ({threads.DEPARTED})
     GROUP BY 1, 2
"""
_PRIVATE: Final = re.compile(
    r"@|://|\d\s*%|\b(?:mcp:|thread:|(?:login|account|user[_ -]?name)(?:\b|_)|user\s*[:=]"
    r"|[a-f0-9]{16,}\b|[a-f0-9]{8}-[a-f0-9]{4}-)",
    re.I,
)
_UNREADABLE: Final = (
    OSError,
    sqlite3.Error,
    HarnessError,
    ValueError,
    TypeError,
    LookupError,
    OverflowError,
    AttributeError,
    RecursionError,
)


def _agents(db: sqlite3.Connection) -> Row:
    """How many work and how many were asked for, by provider. One that hangs (`threads.stands`) is neither."""
    running, requested = Counter[str](), Counter[str]()
    since = datetime.fromtimestamp(time.time() - threads.HANGS_S, UTC).isoformat()[:19]
    for provider, state, count in db.execute(_ACTIVE, (since,)):
        name = normalize_provider(str(provider or ""))
        label = goes_on.NAMES.get(name, "unknown")
        if state == threads.RUNNING:
            running[label] += count
        elif state in threads.REQUESTED:
            requested[label] += count
    return {"agents": dict(running), "requested": dict(requested)}


@lru_cache(1)
def _rules(path: Path, _version: Signature) -> leak.Ruleset:
    """Compile a private list once per revision in the minute publisher."""
    return leak.Ruleset.local(leak.Denylist.load(path))


_BUILTINS: Final = leak.Ruleset.local()


def _name(value: object, rules: leak.Ruleset | None, fallback: str) -> str:
    """Neither a missing title nor an unsafe one is ever replaced by its ID."""
    if not rules or not isinstance(value, str) or not value:
        return fallback
    text = threads.one_line(value, len(value))
    if _PRIVATE.search(text) or rules.spans(text) or credential_text.find(text):
        return fallback
    return threads.one_line(text, 80) or fallback


def _names(config: HarnessPaths) -> leak.Ruleset | None:
    private = config.leak_denylist
    try:
        return _rules(private, signature(private.stat()))
    except FileNotFoundError:
        return None if private.is_symlink() else _BUILTINS
    except _UNREADABLE:
        return None


def observed(config: HarnessPaths, runs: list[Row]) -> list[Row]:
    """Direct reports know the manager's start time, even for a run that has no group yet."""
    rules = _names(config)
    return [
        {
            "name": _name(r.get("label") or r.get("for"), rules, "run"),
            **(
                {"seconds": age}
                if type(age := r.get("since_s")) is int and age >= 0
                else {}
            ),
        }
        for r in runs
    ]


def _t3(out: Row, ids: list[str]) -> dict[str, str]:
    """One snapshot unless the two projections have different versions."""
    functions = ("coalesce", "nullif", "json_valid", "json_extract", "count", "max")
    columns = dict(_COLUMNS)
    if ids:
        columns[_THREADS] = {**columns[_THREADS], **_TITLES[_THREADS]}
    try:
        with t3_runs.table_reader(
            columns, _INDEXES, functions=functions, queries=("candidates",), wait=0
        ) as db:
            out.update(_agents(db))
            return dict(db.execute(_BY_ID, (json.dumps(ids),))) if ids else {}
    except HarnessError as exc:
        if exc.code != "t3_run_schema" or not ids:
            raise
    # On a schema change keep whichever projection is still usable. Never retry a busy store.
    try:
        with t3_runs.table_reader(
            _COLUMNS, _INDEXES, functions=functions, queries=("candidates",), wait=0
        ) as db:
            out.update(_agents(db))
    except HarnessError:
        with t3_runs.table_reader(_TITLES, {}, functions=(), wait=0) as db:
            return dict(db.execute(_BY_ID, (json.dumps(ids),)))
    return {}


def _who(state: Path, now: float, rules: leak.Ruleset | None) -> Row:
    """CPU remains measurable without T3. Missing CPU readings never hide agent counts."""
    rows: list[tuple[str, float]] | None
    try:
        rows = listener_cpu.busiest(state, now, 3, wait=0)
    except _UNREADABLE:
        rows = None
    out: Row = {}
    try:
        titles = _t3(out, [key for key, _ in rows] if rows and rules else [])
    except _UNREADABLE:
        titles = {}
    if rows is not None and all(used and 0 < used < math.inf for _, used in rows):
        out["top"] = [
            {
                "name": _name(titles.get(key), rules, "untitled"),
                "seconds": round(used, 2),
            }
            for key, used in rows
        ]
    return out


def _runs(
    config: HarnessPaths, now: float, rules: leak.Ruleset | None
) -> list[Row] | None:
    folder = config.state / "room" / "1"
    if config.platform != "linux" or not (folder / "runs").is_dir():
        return None
    runs = run_service.UserServices(folder).activity(now)
    return [
        {
            "name": _name(label, rules, "run"),
            **({"seconds": int(age)} if age is not None else {}),
        }
        for label, age in sorted(runs, key=lambda row: -(row[1] or 0))
    ]


def _room(models: Row, checked: float, now: float) -> Row:
    """Full only if every offered model is blocked. The first one to clear needs all its blocking windows to reset."""
    unknown = {"state": "unknown"}
    if (
        not models
        or type(checked) not in (int, float)
        or not 0 <= now - checked <= limits_read.OLD_S
    ):
        return unknown
    blocked: list[float] = []
    resets: list[float] = []
    used = False
    room = missing = False
    for windows in models.values():
        # The same model-specific windows, expiry and threshold as places.used and places.account.
        amount = roster_advice.available(windows, checked, now, limits_read.OLD_S)
        if any(
            type(n) not in (int, float) or not math.isfinite(n)
            for w in windows
            for n in w
        ):
            missing = True
            continue
        resets.extend(end for _, end in windows if now < end < neighbours_list.LATEST)
        if amount is None:
            missing = True
            continue
        used |= amount > 0
        if amount >= places.FULL:
            ends = [end for percent, end in windows if percent >= places.FULL]
            blocked.append(max(ends) if all(ends) else 0)
        else:
            room = True
    result: Row = {"state": "full" if not room else "partly" if used else "empty"}
    if missing:
        result = {"state": "partly"} if room and used else unknown
    times = resets if room or missing else blocked
    if times and all(now < t < neighbours_list.LATEST for t in times):
        result["reset"] = min(times)
    return result


def providers(offer: Mapping[str, Any], now: float) -> Row:
    """Use the shared offer at display time, so a reset never needs a second copy of the windows."""
    found = {name: {"state": "unknown"} for name in goes_on.NAMES.values()}
    for provider, name in goes_on.NAMES.items():
        try:
            if provider in offer.get("providers", ()):
                found[name] = _room(
                    offer["capacity"][provider], offer["read"][provider], now
                )
        except _UNREADABLE:
            found[name] = {"state": "unknown"}
    return found


def summary(config: HarnessPaths, now: float) -> Row:
    """One local reading. Missing sections are unknown, empty counts or lists were read successfully."""
    rules = _names(config)
    result = _who(config.state, now, rules)
    try:
        if (runs := _runs(config, now, rules)) is not None:
            result["runs"] = runs
    except _UNREADABLE:
        return result  # No manager. Render shows this section as unknown.
    return result


def render(activity: Mapping[str, Any]) -> str:
    """One line beside the machine, also for a machine that could read only part of it."""

    def section(key: str, text: str, empty: str = "none") -> str:
        return text or (empty if key in activity else "unknown")

    def items(key: str) -> str:
        return ", ".join(
            f"{row['name']} {row['seconds']:g}s"
            if "seconds" in row
            else f"{row['name']} (time unknown)"
            for row in activity.get(key, ())
        )

    def agents(key: str) -> str:
        counts = activity.get(key, {})
        return section(
            key,
            ", ".join(
                f"{count} {name}"
                if name != "unknown"
                else f"{count} (provider unknown)"
                for name, count in counts.items()
            ),
        )

    rooms: list[str] = []
    for name, row in activity.get("providers", {}).items():
        reset = day(row["reset"]) if row.get("reset") else "unknown"
        what = (
            "room after"
            if row["state"] == "full" and row.get("reset")
            else "next reset"
        )
        when = (
            f" ({what} {reset})"
            if row["state"] != "unknown" or row.get("reset")
            else ""
        )
        rooms.append(f"{name} {row['state']}{when}")
    return " · ".join(
        (
            "running agents " + agents("agents"),
            "requested " + agents("requested"),
            "CPU last hour (completed Claude commands only) "
            + section("top", items("top"), "none measured"),
            "heavy runs since launch " + section("runs", items("runs")),
            "providers " + (", ".join(rooms) or "unknown"),
        )
    )
