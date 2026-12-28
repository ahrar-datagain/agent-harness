"""How much of each account is used, when T3 has read that, and to have T3 read it again.

T3 repeats a reading by itself only while a client says that somebody uses it (`leaseMayRunScopedWork` in its program). With all of
them away the last number stays, and it says nothing after a while: on 26 December 2026 it said 32 % for Claude, and it was 62 %."""

import json
import time
from collections.abc import Collection, Mapping
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from typing import Any, Final, cast

from harness_core import files, paths
from harness_core.catalog import Catalog
from harness_core.errors import HarnessError

PROVIDERS: Final = ("claudeAgent", "codex", "antigravity")
OLD_S: Final = 1800
_RENEW_S: Final = 15 * 60
"""Seven simultaneous renewals can take nine minutes with 30 s between looks. Leave time for retries and publication."""
AGAIN_S: Final = 240
"""So often at most T3 is asked for one account on one machine. Whoever stands still is looked at every five minutes, and each of
these looks has to find it due."""
_WAITS_S: Final = 35
"""T3 allows a Gemini usage probe 30 seconds. Its cache write can follow the answer."""
_FILE: Final = "limits_asked.json"


def read_at(catalog: Catalog, instance: str) -> float:
    """0 if T3 has never read it."""
    at = (catalog.usage_limits(instance) or {}).get("checked_at")
    return datetime.fromisoformat(at).timestamp() if at else 0.0


def _asked(file: Path) -> dict[str, float]:
    with suppress(HarnessError):
        last: object = files.read_state(file, default={})
        if isinstance(last, dict):
            return {
                k: float(v)
                for k, v in cast(dict[str, object], last).items()
                if isinstance(v, (int, float))
            }
    return {}


def _readings(
    catalog: Catalog, instances: Collection[str], state: Path
) -> dict[str, float]:
    # A request is not a failure. Invalidate only the specific reading that
    # survived a failed refresh. A later publication clears this on its own.
    asked = _asked(state / _FILE)
    found = {one: read_at(catalog, one) for one in instances}
    return {
        one: 0.0 if at == asked.get("failed:" + one) else at
        for one, at in found.items()
    }


def _failed(state: Path, old: Mapping[str, float]) -> None:
    file = state / _FILE
    with files.exclusive_lock(file.with_suffix(".lock"), timeout_s=1):
        kept = _asked(file)
        kept.update({"failed:" + one: at for one, at in old.items()})
        files.atomic_write(file, json.dumps(kept).encode())


def said(
    catalog: Catalog, instances: Collection[str], *, state: Path | None = None
) -> dict[str, Any]:
    """For the other machines: how much of each limit of each account is used, in percent, when that limit begins anew, 0 where
    nobody knows, and when that was read."""
    from harness_core import roster_advice

    # Resolve the full model and provider scopes here, before the compact legacy
    # window list loses them. Never advertise a model that T3 does not offer.
    capacity = {i: roster_advice.measured(catalog, i) for i in instances}
    models: dict[str, dict[str, list[list[float]]]] = {i: {} for i in instances}
    for provider, _, slug in catalog.models():
        if provider in capacity:
            models[provider][slug] = capacity[provider].windows_for(slug)
    used: dict[str, dict[str, list[float]]] = {}
    for instance in instances:
        windows = (catalog.usage_limits(instance) or {}).get("windows", ())
        used[instance] = {
            one.get("id", one["kind"]): [round(one["usedPercent"]), at]
            for one in windows
            for reset in [one.get("resetsAt")]
            for at in [datetime.fromisoformat(reset).timestamp() if reset else 0.0]
        }
    return {
        "used": used,
        "read": _readings(catalog, instances, state or paths.resolve().state),
        "capacity": models,
    }


def fresh(config: paths.HarnessPaths, catalog: Catalog, empty: Mapping[str, float] | None = None, below: float = 100, *, age: float = OLD_S) -> Catalog:  # fmt: skip
    """What T3 knows now, after it has read again whatever is older than half an hour. T3 does that with its own sign-ins, as it
    does while somebody uses it. If it can't, the old number stands there, and nobody takes that for room.

    If somebody stands still, `empty` says when each account was empty last. One of which `below` percent or more are used, or
    that was empty after it was read, is then read again at each look: whoever pays for it can sign in with another one at any
    time, and T3 notices that only when it reads it."""
    now, old = catalog.now.timestamp(), dict[str, float]()
    resets: dict[str, float] = {}
    for one in catalog.ready():
        if one not in PROVIDERS:
            continue
        usage = catalog.usage_limits(one) or {}
        at, windows = read_at(catalog, one), usage.get("windows", ())
        retry = not windows or usage.get("unavailable") or usage.get("needs_access")
        full = empty is not None and (at <= empty.get(one, 0.0) or any(its["usedPercent"] >= below for its in windows))  # fmt: skip
        reset = max(
            (
                when
                for row in windows
                if row.get("resetsAt")
                and (when := datetime.fromisoformat(row["resetsAt"]).timestamp()) <= now
            ),
            default=0.0,
        )
        if reset:
            resets[one] = reset
        if reset or at > now or now - at >= (AGAIN_S if full or retry else age):
            old[one] = at
    due = _due(config, old, now, resets) if old else []
    if not due:
        return catalog
    from harness_core import move_t3

    try:
        move_t3.read_limits(due)
    except move_t3.Changed, move_t3.Refused, move_t3.Lost:
        _failed(config.state, {one: old[one] for one in due})
        return catalog
    # It answers before the number stands in its file.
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
    """One turn per provider and minute by the keeper's clock. Only names go over the line."""
    from harness_core import migration_view, neighbours, neighbours_list

    with neighbours.writing(state, 1) as db:
        now = time.time()
        last = migration_view.kept(db, "limits_minute").get("limits_minute", {})
        granted = [
            one
            for one in PROVIDERS
            if one in ask["providers"] and now - last.get(one, 0.0) >= 60
        ]
        if granted:
            neighbours_list.keep(
                db, now, limits_minute=last | dict.fromkeys(granted, now)
            )
    return {"ok": True, "providers": granted}


def _due(config: paths.HarnessPaths, old: Mapping[str, float], now: float, resets: Mapping[str, float]) -> list[str]:  # fmt: skip
    """Check local cooldown twice, without holding its lock while asking the keeper."""
    from harness_core import handed, machines, neighbours

    file = config.ensure_state_dir(config.state) / _FILE

    def eligible(last: Mapping[str, float], one: str) -> bool:
        # A request in the old window cannot tell us anything about the new one.
        at = last.get(one, 0.0)
        return at < resets.get(one, 0.0) or not 0 <= now - at < AGAIN_S

    previous = _asked(file)
    names = [one for one in old if eligible(previous, one)]
    if not names:
        return []
    try:
        keeper = machines.keeper(machines.load(config))
        result = handed.there(config, keeper, {"do": "limits", "providers": names})
        if not result.get("providers"):
            return []
    except neighbours.broken():
        # A lost answer might have used the turn. Retry on the next look.
        return []
    with (
        suppress(HarnessError),
        files.exclusive_lock(file.with_suffix(".lock"), timeout_s=0),
    ):
        asked = _asked(file)
        due = [
            one for one in names if one in result["providers"] and eligible(asked, one)
        ]
        if due:
            files.atomic_write(file, json.dumps(asked | dict.fromkeys(due, now)).encode())  # fmt: skip
        return due
    return []


def tend(config: paths.HarnessPaths) -> None:
    """The listener's periodic look, even without a T3 client. Never wait in the front or a hook."""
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
            kept = (
                migration_view.kept(db, "here", "offer", "last_agent", "counts")
                if db
                else {}
            )
        if kept.get("here", {}).get("id", here) != here:
            return
        machine_fit.observe(config, time.time())
        rules = places_files.rules(config)
        peers = machines.load(config)
        receives = rules.reader_slots or (rules.take and peers)
        # Before the first look after an upgrade there is only a count. A
        # linked lead can have active agents while accepting no remote starts.
        last = kept.get("last_agent")
        recent = (
            (peers and kept.get("counts", {}).get(here))
            if last is None
            else 0 <= time.time() - last <= 86400
        )
        if not receives and not recent:
            return
        snapshot = fresh(config, Catalog(), age=_RENEW_S)
        offer = kept.get("offer", {}).get("said", {})
        health = listener_cost.pressure(state)
        old_busy = offer.get("t3_main", 0) > listener_cost.T3_BUSY
        busy = health.get("t3_main", 0) > listener_cost.T3_BUSY
        # Only a busy reading affects placement. Keep that warning current and
        # withdraw it promptly. Ordinary samples can travel with the next look.
        changed = old_busy != busy or (
            busy
            and health["t3_at"] - offer.get("t3_at", 0) >= listener_cost.T3_PUBLISH_S
        )
        if not changed and offer.get("read", {}) == _readings(
            snapshot, snapshot.ready(), state
        ):
            return
        # A quiet machine has no edits to start the next exchange. Keep its
        # repository identities and expire only the minute cache of the offer.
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
        # A broken or incomplete local snapshot is retried on the next pass.
        return
