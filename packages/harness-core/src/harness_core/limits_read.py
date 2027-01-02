import json
import time
from collections.abc import Collection, Mapping
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from typing import Any, Final, NamedTuple, cast
from weakref import WeakKeyDictionary

from harness_core import active_summary, files, paths
from harness_core import public_resets as public_resets
from harness_core.catalog import Catalog
from harness_core.errors import HarnessError

PROVIDERS: Final = ("claudeAgent", "codex", "antigravity")
OLD_S: Final = 1800
_RENEW_S: Final = 15 * 60
AGAIN_S: Final = 240
_WAITS_S: Final = 35
_FILE: Final = "limits_asked.json"


class Snapshot(NamedTuple):
    status: dict[str, Any]
    unverified: set[tuple[str, str]]


_LOCAL: Final = WeakKeyDictionary[Catalog, Snapshot]()


def read_at(catalog: Catalog, instance: str) -> float:
    at = (catalog.usage_limits(instance) or {}).get("checked_at")
    return datetime.fromisoformat(at).timestamp() if at else 0.0


def _asked(file: Path) -> dict[str, float]:
    with suppress(HarnessError):
        last: object = files.read_state(file, default={})
        if isinstance(last, dict):
            return {k: float(v) for k, v in cast(dict[str, object], last).items() if isinstance(v, (int, float))}
    return {}


def _readings(catalog: Catalog, instances: Collection[str], state: Path | None) -> dict[str, float]:
    found = {one: read_at(catalog, one) for one in instances}
    if state is None and catalog.home != paths.t3_home():
        return found
    asked = _asked((state or paths.resolve().state) / _FILE)
    return {one: 0.0 if at == asked.get("failed:" + one) else at for one, at in found.items()}


def _failed(state: Path, old: Mapping[str, float]) -> None:
    file = state / _FILE
    with files.exclusive_lock(file.with_suffix(".lock"), timeout_s=1):
        kept = _asked(file)
        kept.update({"failed:" + one: at for one, at in old.items()})
        files.atomic_write(file, json.dumps(kept).encode())
        _LOCAL.clear()


def _snapshot(catalog: Catalog, instances: Collection[str], state: Path | None) -> Snapshot:
    from harness_core import roster_advice

    capacity = {i: roster_advice.measured(catalog, i) for i in instances}
    models: dict[str, dict[str, list[list[float]]]] = {i: {} for i in instances}
    unverified: set[tuple[str, str]] = set()
    for provider, _, slug in catalog.models():
        if provider in capacity:
            verify = provider in catalog.usage_allowed and provider in ("codex", "claudeAgent")
            models[provider][slug], verified = capacity[provider].resolved(slug, verify=verify)
            if verify and not verified:
                unverified.add((provider, slug))
    used: dict[str, dict[str, list[float]]] = {}
    for instance in instances:
        windows = (catalog.usage_limits(instance) or {}).get("windows", ())
        used[instance] = {
            one.get("id", one["kind"]): [round(one["usedPercent"]), at]
            for one in windows
            for reset in [one.get("resetsAt")]
            for at in [datetime.fromisoformat(reset).timestamp() if reset else 0.0]
        }
    status = {
        "used": used,
        "read": _readings(catalog, instances, state),
        "capacity": models,
    }
    return Snapshot(status, unverified)


def said(catalog: Catalog, instances: Collection[str], *, state: Path | None = None) -> dict[str, Any]:
    return _snapshot(catalog, instances, state).status


def snapshot(catalog: Catalog, *, reread: bool = False) -> Snapshot:
    if reread:
        _LOCAL.pop(catalog, None)
    current = _LOCAL.setdefault(catalog, Snapshot({}, set()))
    if not current.status:
        measured = _snapshot(catalog, catalog.enabled_instances, None)
        current.unverified.update(measured.unverified)
        current.status.update(measured.status)
    return current


def local(catalog: Catalog, *, reread: bool = False) -> dict[str, Any]:
    return snapshot(catalog, reread=reread).status


def _pending(state: Path, now: float) -> int | None:
    from harness_core import migration_view, neighbours, places, threads

    try:
        with neighbours.opened(state, 0.1) as db:
            if db is None:
                return None
            db.execute("BEGIN")
            here = migration_view.kept(db, "here").get("here", {}).get("id")
            if not here or here != threads.machine() or not db.execute("SELECT 1 FROM kept WHERE name='reservations'").fetchone():
                return None
            held = places.reservations(db, now)
            return sum(row["to"] == here for row in held.values())
    except (*neighbours.broken(), AttributeError, LookupError, TypeError, OverflowError):
        return None


class LocalUsage(NamedTuple):
    summary: active_summary.Summary
    pending: int | None

    def checked(self, catalog: Catalog) -> LocalUsage:
        from harness_core import places

        if not self.summary.targets:
            return self
        state = paths.resolve().state
        now = catalog.current_time().timestamp()
        pending = self.pending if type(self.pending) is int and self.pending >= 0 else None
        if pending == 0:
            pending = _pending(state, now)
        providers = {name for (name, _), row in self.summary.targets.items() if row.windows}
        if not all(_readings(catalog, providers, state).values()) or not self.summary.current(catalog):
            return LocalUsage(active_summary.Summary("unavailable"), None)
        if not 0 <= catalog.current_time().timestamp() - catalog.now.timestamp() < places.FRESH_S:
            pending = None
        return LocalUsage(self.summary, pending)


def for_advice(catalog: Catalog) -> LocalUsage:
    summary = active_summary.read(catalog)
    pending = _pending(paths.resolve().state, catalog.now.timestamp()) if summary.targets else None
    return LocalUsage(summary, pending)


def fresh(
    config: paths.HarnessPaths,
    catalog: Catalog,
    empty: Mapping[str, float] | None = None,
    below: float = 100,
    *,
    age: float = OLD_S,
    reports: Mapping[str, float] | None = None,
) -> Catalog:
    now, old = catalog.now.timestamp(), dict[str, float]()
    resets: dict[str, float] = {}
    only_report: set[str] = set()
    for one in catalog.ready():
        if one not in PROVIDERS:
            continue
        usage = catalog.usage_limits(one) or {}
        at, windows = read_at(catalog, one), usage.get("windows", ())
        retry = not windows or usage.get("unavailable") or usage.get("needs_access")
        full = empty is not None and (at <= empty.get(one, 0.0) or any(its["usedPercent"] >= below for its in windows))
        reset = max(
            (when for row in windows if row.get("resetsAt") and (when := datetime.fromisoformat(row["resetsAt"]).timestamp()) <= now),
            default=0.0,
        )
        if reset:
            resets[one] = reset
        if reset or at > now or now - at >= (AGAIN_S if full or retry else age):
            old[one] = at
        if reports and 0 < at < (reported := reports.get(one, 0)) <= now and catalog.instances.get(one) == one:
            resets[one] = max(reset, reported)
            if one not in old:
                only_report.add(one)
                old[one] = at
    due = _due(config, old, now, resets, only_report) if old else []
    if not due:
        return catalog
    from harness_core import move_t3

    try:
        move_t3.read_limits(due)
    except move_t3.Changed, move_t3.Refused, move_t3.Lost:
        _failed(config.state, {one: old[one] for one in due})
        return catalog
    until = time.monotonic() + _WAITS_S
    while True:
        catalog = Catalog(home=catalog.home)
        pending = {one: old[one] for one in due if read_at(catalog, one) == old[one]}
        if not pending:
            return catalog
        if time.monotonic() >= until:
            _failed(config.state, pending)
            return catalog
        time.sleep(0.5)


def grant(state: Path, ask: dict[str, Any]) -> dict[str, Any]:
    from harness_core import migration_view, neighbours, neighbours_list

    with neighbours.writing(state, 1) as db:
        now = time.time()
        kept = migration_view.kept(db, "limits_minute", "called")
        last = kept.get("limits_minute", {})
        granted = [one for one in PROVIDERS if one in ask["providers"] and now - last.get(one, 0.0) >= 60]
        changes: dict[str, Any] = {}
        if granted:
            changes["limits_minute"] = last | dict.fromkeys(granted, now)
        if (keeper := ask.get("keeper")) and keeper == kept.get("called") and any(one in ask["providers"] for one in PROVIDERS):
            changes["limits_keeper"] = {"name": keeper, "at": now}
        if changes:
            neighbours_list.keep(db, now, **changes)
    return {"ok": True, "providers": granted}


def _due(config: paths.HarnessPaths, old: Mapping[str, float], now: float, resets: Mapping[str, float], only_report: set[str]) -> list[str]:
    from harness_core import handed, machines, neighbours

    file = config.ensure_state_dir(config.state) / _FILE

    def eligible(last: Mapping[str, float], one: str) -> bool:
        at = last.get(one, 0.0)
        return at < resets.get(one, 0.0) or (one not in only_report and not 0 <= now - at < AGAIN_S)

    previous = _asked(file)
    names = [one for one in old if eligible(previous, one)]
    if not names:
        return []
    try:
        keeper = machines.keeper(machines.load(config))
        request: dict[str, Any] = {"do": "limits", "providers": names}
        if keeper and keeper != neighbours.name_here(config.state):
            request["keeper"] = keeper
        result = handed.there(config, keeper, request)
        if not result.get("providers"):
            return []
    except neighbours.broken():
        return []
    with (
        suppress(HarnessError),
        files.exclusive_lock(file.with_suffix(".lock"), timeout_s=0),
    ):
        asked = _asked(file)
        due = [one for one in names if one in result["providers"] and eligible(asked, one)]
        if due:
            files.atomic_write(file, json.dumps(asked | dict.fromkeys(due, now)).encode())
        return due
    return []


def tend(config: paths.HarnessPaths) -> None:
    from harness_core import (
        listener_cost,
        machine_fit,
        machine_sample,
        machines,
        migration_view,
        neighbours,
        neighbours_meet,
        places_files,
        threads,
        write_log,
    )

    state = config.state
    try:
        if not (here := threads.machine()) or neighbours_meet.second(state):
            return
        with suppress(OSError, ValueError, HarnessError):
            machine_sample.tend(config)
        with suppress(OSError, ValueError, HarnessError):
            write_log.sample(state)
        with neighbours.opened(state) as db:
            kept = migration_view.kept(db, "here", "offer", "last_agent", "counts", "called", "limits_keeper") if db else {}
        if kept.get("here", {}).get("id", here) != here:
            return
        machine_fit.observe(config, time.time())
        rules = places_files.rules(config)
        peers = machines.load(config)
        receives = rules.reader_slots or (rules.take and (peers or kept.get("offer", {}).get("said", {}).get("links")))
        last = kept.get("last_agent")
        recent = (peers and kept.get("counts", {}).get(here)) if last is None else 0 <= time.time() - last <= 86400
        offer = kept.get("offer", {}).get("said", {})
        keeper = public_resets.source(config, known=(machines.keeper(peers), kept))
        feed = public_resets.read(config, keeper, time.time(), poll=True)
        changed = offer.get("public_resets", {}) != (feed if keeper == "" else {})
        if receives or recent:
            before = Catalog()
            snapshot = fresh(config, before, age=_RENEW_S, reports=public_resets.reports(feed, before.now.timestamp()))
            public_resets.remember(state, feed, before, snapshot)
            health = listener_cost.pressure(state)
            old_busy = offer.get("t3_main", 0) > listener_cost.T3_BUSY
            busy = health.get("t3_main", 0) > listener_cost.T3_BUSY
            changed |= old_busy != busy or (busy and health["t3_at"] - offer.get("t3_at", 0) >= listener_cost.T3_PUBLISH_S)
            changed |= offer.get("read", {}) != _readings(snapshot, snapshot.ready(), state)
        if not changed:
            return
        if not neighbours.switched_on():
            return
        with neighbours.writing(state, 1) as db:
            db.execute(
                "UPDATE kept SET at = 0 WHERE name = 'offer' AND at > ?",
                (time.time() - 60,),
            )
        if neighbours.wants(state, str(config.home), time.time()):
            neighbours.begin()
    except (*neighbours.broken(), places_files.Stays, LookupError, TypeError):
        return
