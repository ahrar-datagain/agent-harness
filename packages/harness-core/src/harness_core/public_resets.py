import json
import re
import time
import zlib
from contextlib import closing, suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, cast

from harness_core import files, paths
from harness_core.catalog import Catalog, Report
from harness_core.errors import HarnessError

if TYPE_CHECKING:
    from http.client import HTTPSConnection
    from threading import Thread

_PRODUCTS: Final = {"codex": "codex", "claude": "claudeAgent", "antigravity": "antigravity"}
_POLL_S: Final = 300
_EXCHANGE_S: Final = 10
_FEED_S: Final = 25 * 60
_REPORT_S: Final = 48 * 3600
_EARLY_S: Final = 3600
_MIN_WINDOW_MOVE_S: Final = 60
_DROP_POINTS: Final = 10
_REMAINING_FRACTION: Final = 0.5
_KEEPER_S: Final = 3600
_MAX_BYTES: Final = 32 * 1024
_CACHE: Final = "public_resets.json"
_HISTORY: Final = "reset_windows.json"
_ODD: Final = (ValueError, TypeError, AttributeError, LookupError, OverflowError, RecursionError)
_fetching: Thread | None = None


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


def _exchange(connection: HTTPSConnection, cache: Report) -> Report:
    headers = {"User-Agent": "HTTP-Client", "Accept": "application/json"}
    tag = cache.get("etag", "")
    if "public_resets" in cache and re.fullmatch(r'(?:W/)?"[!#-~]{1,256}"', tag):
        headers["If-None-Match"] = tag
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


def _get(cache: Report) -> Report:
    import socket
    from concurrent.futures import Future
    from http.client import HTTPSConnection
    from threading import Thread

    global _fetching
    if _fetching and _fetching.is_alive():
        raise TimeoutError
    until = time.monotonic() + _EXCHANGE_S
    result = Future[Report]()
    stream: socket.socket | None = None

    def fetch() -> None:
        nonlocal stream
        try:
            with closing(HTTPSConnection("reset-tracker.com", timeout=3)) as connection:
                connection.connect()
                stream = connection.sock
                if time.monotonic() >= until:
                    raise TimeoutError
                answer = _exchange(connection, cache)
            result.set_result(answer)
        except Exception as exc:
            result.set_exception(exc)

    _fetching = Thread(target=fetch, daemon=True)
    _fetching.start()
    try:
        return result.result(timeout=max(0, until - time.monotonic()))
    except TimeoutError:
        if stream is not None:
            with suppress(OSError):
                stream.shutdown(socket.SHUT_RDWR)
        raise


def _poll(file: Path) -> None:
    from http.client import HTTPException

    lock = file.with_suffix(".lock")
    with suppress(HarnessError, OSError, HTTPException, RuntimeError, *_ODD):
        with files.exclusive_lock(lock, timeout_s=0):
            cache = _stored(file)
            now = time.time()
            if 0 < cache.get("next", 0) - now <= 2 * _POLL_S:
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


def _linked(config: paths.HarnessPaths, now: float) -> Report:
    from harness_core import linked_places, machines, neighbours, neighbours_place

    query = """SELECT peer.key, peer.value->'$.offer.public_resets'
               FROM kept k, json_each(k.said) peer
               WHERE k.name='connected' AND peer.type='object'
               AND peer.value->'unavailable' IS NULL AND peer.value->'$.offer.native' IS NULL
               AND json_type(peer.value, '$.at') IN ('integer','real')
               AND ?1 - (peer.value->>'at') BETWEEN 0 AND ?2
               AND peer.value->'$.offer.public_resets' IS NOT NULL"""
    with suppress(*neighbours.broken(), *_ODD):
        with neighbours.opened(config.state, 0.1) as db:
            rows = db.execute(query, (now, neighbours_place.FRESH_S)).fetchall() if db else []
        if not rows or machines.keeper(machines.load(config)):
            return {}
        links = linked_places.current(routes=False)
        reports = [raw for machine, raw in rows if (link := links.get(machine)) and link.access == "full-access"]
        if len(reports) == 1:
            feed = clean({"public_resets": json.loads(reports[0])}).get("public_resets", {})
            return feed if feed.get("events") else {}
    return {}


def read(config: paths.HarnessPaths, keeper: str | None, now: float, *, poll: bool = False) -> Report:
    if keeper is None:
        return _linked(config, now)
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
        if row.get("invalid_scope") or row.get("missing_kind") or not row.get("id") or not row.get("resetsAt"):
            continue
        scope = [sorted(row[k]) if k in row else None for k in ("modelIds", "providerIds")]
        key = json.dumps([row["kind"], row["id"], row.get("windowDurationMins"), *scope])
        windows[key] = [] if key in windows else [_timestamp(row["resetsAt"]), row["usedPercent"]]
    return {key: value for key, value in windows.items() if value}


def _drop(before: float, after: float) -> bool:
    return before - after >= _DROP_POINTS and after <= before * _REMAINING_FRACTION


def _changes(prior: Report, at: float, windows: dict[str, list[float]]) -> Report:
    pending: Report = {}
    changes: Report = {"pending": pending}
    for key, (end, used) in windows.items():
        old = prior.get("windows", {}).get(key)
        if not old or at >= min(old[0], end):
            continue
        previous_end, before = old
        if end - previous_end >= _MIN_WINDOW_MOVE_S and _drop(before, used):
            changes["moved"] = {"previous": prior["at"], "at": at, "evidence": "window moved", "before": before, "after": used}
        elif abs(end - previous_end) < _MIN_WINDOW_MOVE_S:
            if first := prior.get("pending", {}).get(key):
                if at < first["end"] and abs(first["end"] - end) < _MIN_WINDOW_MOVE_S and _drop(first["before"], used):
                    changes["sustained"] = first | {"evidence": "use fell, same deadline", "follow_up": used, "follow_up_at": at}
            if _drop(before, used):
                pending[key] = {"previous": prior["at"], "at": at, "before": before, "after": used, "end": previous_end}
    return changes


def _observe(prior: Report, usage: Report, report: float, account: str, credits: int | None) -> Report:
    at = _timestamp(usage["checked_at"])
    if not account:
        return {"at": at}
    if prior.get("account") != account or at < prior.get("at", 0) or (credits is not None and prior.get("credits", 0) > credits):
        prior = {}
    if at > prior.get("at", 0):
        windows = _windows(usage)
        if not windows:
            return {}
        prior = prior | _changes(prior, at, windows) | {"at": at, "windows": windows, "account": account, "credits": credits}
    if report and at > report:
        for kind in ("moved", "sustained"):
            change = prior.get(kind)
            if change and report - _EARLY_S <= change["at"] <= at and 0 < change["previous"] <= report:
                return prior | {"confirmed": report, "proof": change}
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
        provider = catalog.providers[name]
        account = provider.reset_account if name == "antigravity" or provider.reset_credits is not None else ""
        with suppress(*_ODD):
            seen[name] = _observe(history.get(name, {}), usage, resets.get(name, 0), account, provider.reset_credits)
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
        elif reading.get("confirmed") == at and (proof := reading.get("proof")) and at - _EARLY_S <= proof["at"] <= reading["at"] <= now:
            status["status"] = "confirmed by our account"
            status["changed_at"] = _iso(proof["at"])
            status["evidence"] = proof["evidence"]
            status["used_before"] = proof["before"]
            status["used_after"] = proof["after"]
            if "follow_up" in proof:
                status["used_follow_up"] = proof["follow_up"]
                status["follow_up_at"] = _iso(proof["follow_up_at"])
        else:
            status["status"] = "announced"
