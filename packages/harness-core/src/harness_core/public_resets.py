import json
import re
import time
import zlib
from contextlib import closing, suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, cast

from harness_core import files, paths
from harness_core.catalog import Catalog, Report
from harness_core.errors import HarnessError

_PRODUCTS: Final = {"codex": "codex", "claude": "claudeAgent", "antigravity": "antigravity"}
_POLL_S: Final = 300
_FEED_S: Final = 25 * 60
_REPORT_S: Final = 48 * 3600
_EARLY_S: Final = 3600
_KEEPER_S: Final = 3600
_MAX_BYTES: Final = 32 * 1024
_CACHE: Final = "public_resets.json"
_HISTORY: Final = "reset_windows.json"
_ODD: Final = (ValueError, TypeError, AttributeError, LookupError, OverflowError, RecursionError)


def _unique(pairs: list[tuple[str, Any]]) -> Report:
    row = dict(pairs)
    if len(row) != len(pairs):
        raise ValueError
    return row


def _invalid(_: str) -> None:
    raise ValueError


def _timestamp(value: str) -> float:
    when = datetime.fromisoformat(value)
    if when.utcoffset() is None:
        raise ValueError
    return when.timestamp()


def _parse(raw: bytes, now: float) -> Report:
    if len(raw) > _MAX_BYTES:
        raise ValueError
    data: Report = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique, parse_constant=_invalid)
    checked = _timestamp(data["checkedAt"])
    if data["schemaVersion"] != "1.0" or not 0 < checked <= now or not isinstance(data["products"], dict):
        raise ValueError
    events: Report = {}
    for product, instance in _PRODUCTS.items():
        with suppress(*_ODD):
            row = cast(Report, data["products"][product])
            event = row["latestEvent"]
            kind = event["type"]
            if event["provider"] != product or event["precision"] != "timestamp" or kind not in ("reset", "banked"):
                continue
            at = _timestamp(event["announcedAt"])
            if not 0 < at <= checked or (kind == "reset" and at != _timestamp(row["latestResetAt"])):
                continue
            completed = event.get("completedAt")
            if completed is not None and not 0 < (completed := _timestamp(completed)) <= checked:
                continue
            events[instance] = {"type": kind, "at": at, "completed": completed}
    return {"checked": checked, "events": events}


def clean(said: Report) -> Report:
    with suppress(*_ODD):
        feed = said["public_resets"]
        checked = feed["checked"]
        if type(checked) not in (int, float) or not 0 < checked < 1e11 or not isinstance(feed["events"], dict):
            return {}
        events: Report = {}
        given = cast(Report, feed["events"])
        for instance in _PRODUCTS.values():
            if instance not in given:
                continue
            event = given[instance]
            kind, at, completed = event["type"], event["at"], event["completed"]
            if kind not in ("reset", "banked") or type(at) not in (int, float) or not 0 < at <= checked:
                continue
            if completed is not None and (type(completed) not in (int, float) or not 0 < completed <= checked):
                continue
            events[instance] = {"type": kind, "at": at, "completed": completed}
        return {"public_resets": {"checked": checked, "events": events}}
    return {}


def _stored(file: Path) -> Report:
    with suppress(HarnessError, *_ODD):
        data = files.read_state(file)
        if isinstance(data, dict):
            return cast(Report, data)
    return {}


def _get(cache: Report) -> Report:
    from http.client import HTTPSConnection

    headers = {"User-Agent": "HTTP-Client", "Accept": "application/json"}
    tag = cache.get("etag", "")
    if "public_resets" in cache and re.fullmatch(r'(?:W/)?"[!#-~]{1,256}"', tag):
        headers["If-None-Match"] = tag
    with closing(HTTPSConnection("reset-tracker.com", timeout=3)) as connection:
        connection.request("GET", "/api/v1/status.json", headers=headers)
        with connection.getresponse() as response:
            if response.status == 304 and "If-None-Match" in headers:
                return cache
            if response.status != 200 or (response.length or 0) > _MAX_BYTES:
                raise ValueError
            body = response.read(_MAX_BYTES + 1)
            if response.length:
                raise ValueError
            report = _parse(body, time.time())
            return {"public_resets": report, "etag": response.getheader("ETag", "")}


def _poll(file: Path) -> None:
    from http.client import HTTPException

    lock = file.with_suffix(".lock")
    with suppress(HarnessError, OSError, HTTPException, *_ODD):
        with files.exclusive_lock(lock, timeout_s=0):
            cache = _stored(file)
            now = time.time()
            if now < cache.get("next", 0):
                return
            reserved = now + 2 * _POLL_S
            files.atomic_write(file, json.dumps(cache | {"next": reserved}).encode())
        result = _get(cache)
        with files.exclusive_lock(lock, timeout_s=1):
            if _stored(file).get("next") == reserved:
                files.atomic_write(file, json.dumps(result | {"next": now + _POLL_S}).encode())


def source(config: paths.HarnessPaths, *, known: tuple[str, Report] | None = None) -> str | None:
    from harness_core import machines, migration_view, neighbours

    with suppress(*neighbours.broken(), *_ODD):
        if known is None:
            keeper = machines.keeper(machines.load(config))
            with neighbours.opened(config.state, 0.1) as db:
                kept = migration_view.kept(db, "called", "limits_keeper") if db else {}
        else:
            keeper, kept = known
        here = kept.get("called")
        if keeper:
            return "" if keeper == here else keeper
        proof = kept.get("limits_keeper", {})
        if here and proof.get("name") == here and 0 <= time.time() - proof["at"] < _KEEPER_S:
            return ""
    return None


def offer(config: paths.HarnessPaths) -> Report:
    return clean(_stored(config.state / _CACHE)) if source(config) == "" else {}


def _remote(state: Path, keeper: str, now: float) -> Report:
    from harness_core import neighbours, neighbours_list, neighbours_place

    query = """SELECT p.said FROM lines l JOIN machines m USING(id)
               JOIN parts p ON p.machine=l.id AND p.name='threads'
               WHERE l.name=?1 AND l.problem='' AND l.id<>''
               AND ?2-l.tried BETWEEN 0 AND ?3 AND ?2-m.heard BETWEEN 0 AND ?3 AND ?2-p.at BETWEEN 0 AND ?3
               AND NOT EXISTS (SELECT 1 FROM kept k, json_each(k.said) r
                               WHERE k.name='refused' AND r.key=l.id AND r.value->'threads' IS NOT NULL)"""
    with suppress(*neighbours.broken(), *_ODD, zlib.error):
        with neighbours.opened(state, 0.1) as db:
            row = db.execute(query, (keeper, now, neighbours_place.FRESH_S)).fetchone() if db else None
        if row:
            part = neighbours_list.unpacked(row[0])
            if not part.get("trouble") and "offer" not in part.get("since", {}):
                return clean(part["offer"]).get("public_resets", {})
    return {}


def read(config: paths.HarnessPaths, keeper: str | None, now: float, *, poll: bool = False) -> Report:
    if keeper is None:
        return {}
    if keeper:
        return _remote(config.state, keeper, now)
    file = config.state / _CACHE
    if poll:
        _poll(file)
    return clean(_stored(file)).get("public_resets", {})


def reports(feed: Report, now: float) -> dict[str, float]:
    if not feed or not 0 <= now - feed["checked"] <= _FEED_S:
        return {}
    return {name: event["at"] for name, event in feed["events"].items() if event["type"] == "reset" and 0 <= now - event["at"] <= _REPORT_S}


def _windows(usage: Report) -> dict[str, list[float]]:
    windows: dict[str, list[float]] = {}
    for row in usage["windows"]:
        if row.get("invalid_scope") or row.get("missing_kind") or not row.get("resetsAt"):
            continue
        key = json.dumps([row.get(k) for k in ("kind", "id", "windowDurationMins", "modelIds", "providerIds")])
        windows[key] = [] if key in windows else [_timestamp(row["resetsAt"]), row["usedPercent"]]
    return {key: value for key, value in windows.items() if value}


def _observe(prior: Report, usage: Report, report: float) -> Report:
    at = _timestamp(usage["checked_at"])
    if at < prior.get("at", 0):
        return {}
    if at > prior.get("at", 0):
        windows = _windows(usage)
        if not windows:
            return {}
        if any(at < old[0] < end and used < old[1] for key, (end, used) in windows.items() if (old := prior.get("windows", {}).get(key))):
            prior = prior | {"previous": prior["at"], "changed": at}
        prior = prior | {"at": at, "windows": windows}
    changed = prior.get("changed", 0)
    if report and changed and at > report and report - _EARLY_S <= changed <= at and 0 < prior["previous"] <= report:
        prior = prior | {"confirmed": report, "seen": changed}
    return prior


def _observed(history: Report, catalog: Catalog, feed: Report) -> Report:
    now = catalog.now.timestamp()
    resets = reports(feed, now)
    ready = set(catalog.ready())
    seen: Report = {}
    for name in _PRODUCTS.values():
        if name not in ready or catalog.instances.get(name) != name:
            continue
        usage = catalog.usage_limits(name)
        if not usage or usage.get("code") or usage["needs_access"] or usage["unavailable"] or not usage["windows"]:
            continue
        with suppress(*_ODD):
            seen[name] = _observe(history.get(name, {}), usage, resets.get(name, 0))
    return seen


def remember(state: Path, feed: Report, before: Catalog, after: Catalog) -> None:
    file = state / _HISTORY
    with suppress(HarnessError, OSError, *_ODD), files.exclusive_lock(file.with_suffix(".lock"), timeout_s=0):
        history = _stored(file)
        seen = _observed(history, before, feed)
        if after is not before:
            seen = _observed(seen, after, feed)
        if seen != history:
            files.atomic_write(file, json.dumps(seen).encode())


def _iso(at: float) -> str:
    return datetime.fromtimestamp(at, UTC).isoformat()


def roster(catalog: Catalog, providers: list[Report]) -> None:
    config = paths.resolve()
    now = catalog.now.timestamp()
    feed = read(config, source(config), now)
    seen = _observed(_stored(config.state / _HISTORY), catalog, feed)
    for provider in providers:
        name = provider["providerInstanceId"]
        status: Report = {"status": "unavailable"}
        provider["public_reset"] = status
        if name not in _PRODUCTS.values() or catalog.instances.get(name) != name or not feed or feed["checked"] > now:
            continue
        status["checked_at"] = _iso(feed["checked"])
        if now - feed["checked"] > _FEED_S:
            status["status"] = "stale"
        event = feed["events"].get(name)
        if not event:
            continue
        at = event["at"]
        if event["type"] == "banked":
            status["banked_grant_at"] = _iso(at)
            continue
        status["announced_at"] = _iso(at)
        status["completed_at"] = _iso(event["completed"]) if event["completed"] else None
        reading = seen.get(name, {})
        if reading.get("at"):
            status["read_at"] = _iso(reading["at"])
        if status["status"] == "stale" or now - at > _REPORT_S:
            status["status"] = "stale"
        elif reading.get("confirmed") == at and at - _EARLY_S <= reading.get("seen", 0) <= reading["at"] <= now:
            status["status"] = "confirmed by our account"
            status["changed_at"] = _iso(reading["seen"])
        else:
            status["status"] = "announced"
