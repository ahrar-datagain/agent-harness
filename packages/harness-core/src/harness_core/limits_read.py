"""How much of each account is used, when T3 has read that, and to have T3 read it again.

T3 repeats a reading by itself only while a client says that somebody uses it (`leaseMayRunScopedWork` in its program). With all of
them away the last number stays, and it says nothing after a while: on 26 December 2026 it said 32 % for Claude, and it was 62 %."""

import json
import time
from collections.abc import Collection, Mapping
from contextlib import suppress
from datetime import datetime
from typing import Any, Final, cast

from harness_core import files, paths
from harness_core.catalog import Catalog
from harness_core.errors import HarnessError

PROVIDERS: Final = ("claudeAgent", "codex", "antigravity")
OLD_S: Final = 1800
AGAIN_S: Final = 240
"""So often at most T3 is asked for one account on one machine. Whoever stands still is looked at every five minutes, and each of
these looks has to find it due."""
_WAITS_S: Final = 5
_FILE: Final = "limits_asked.json"


def read_at(catalog: Catalog, instance: str) -> float:
    """0 if T3 has never read it."""
    at = (catalog.usage_limits(instance) or {}).get("checked_at")
    return datetime.fromisoformat(at).timestamp() if at else 0.0


def said(catalog: Catalog, instances: Collection[str]) -> dict[str, Any]:
    """For the other machines: how much of each limit of each account is used, in percent, when that limit begins anew, 0 where
    nobody knows, and when that was read."""
    used: dict[str, dict[str, list[float]]] = {}
    for instance in instances:
        windows = (catalog.usage_limits(instance) or {}).get("windows", ())
        used[instance] = {
            one.get("id", one["kind"]): [round(one["usedPercent"]), at]
            for one in windows
            for reset in [one.get("resetsAt")]
            for at in [datetime.fromisoformat(reset).timestamp() if reset else 0.0]
        }
    return {"used": used, "read": {one: read_at(catalog, one) for one in instances}}


def fresh(config: paths.HarnessPaths, catalog: Catalog, empty: Mapping[str, float] | None = None, below: float = 100) -> Catalog:  # fmt: skip
    """What T3 knows now, after it has read again whatever is older than half an hour. T3 does that with its own sign-ins, as it
    does while somebody uses it. If it can't, the old number stands there, and nobody takes that for room.

    If somebody stands still, `empty` says when each account was empty last. One of which `below` percent or more are used, or
    that was empty after it was read, is then read again at each look: whoever pays for it can sign in with another one at any
    time, and T3 notices that only when it reads it."""
    now, old = catalog.now.timestamp(), dict[str, float]()
    for one in catalog.ready():
        if one not in PROVIDERS:
            continue
        at, windows = read_at(catalog, one), (catalog.usage_limits(one) or {}).get("windows", ())  # fmt: skip
        full = empty is not None and (at <= empty.get(one, 0.0) or not windows or any(its["usedPercent"] >= below for its in windows))  # fmt: skip
        if now - at > (AGAIN_S if full else OLD_S):
            old[one] = at
    due = _due(config, old, now) if old else {}
    if not due:
        return catalog
    from harness_core import move_t3

    try:
        move_t3.read_limits(due)
    except move_t3.Changed, move_t3.Refused, move_t3.Lost:
        return catalog
    # It answers before the number stands in its file.
    until = time.monotonic() + _WAITS_S
    while True:
        catalog = Catalog(home=catalog.home)
        if all(read_at(catalog, one) > old[one] for one, says in due.items() if says) or time.monotonic() > until:  # fmt: skip
            return catalog
        time.sleep(0.5)


def _due(config: paths.HarnessPaths, old: Mapping[str, float], now: float) -> dict[str, bool]:  # fmt: skip
    """Those of them for which nobody here has asked in the last minutes, and whether T3 could read each the last time. If it
    couldn't, nobody waits for it again. Two may look at the same moment."""
    file = config.ensure_state_dir(config.state) / _FILE
    with (
        suppress(HarnessError),
        files.exclusive_lock(file.with_suffix(".lock"), timeout_s=0),
    ):
        last: object = {}
        # Whatever can't be read there says nothing. A harness from before kept one time for all.
        with suppress(HarnessError):
            last = files.read_state(file, default={})
        kept = cast(dict[str, object], last) if isinstance(last, dict) else {}
        asked = {one: float(at) for one, at in kept.items() if isinstance(at, (int, float))}  # fmt: skip
        # T3 may write whole seconds, so its number of this moment can look a second older than the question.
        due = {one: at > asked.get(one, 0.0) - 1 for one, at in old.items() if not 0 <= now - asked.get(one, 0.0) < AGAIN_S}  # fmt: skip
        if due:
            files.atomic_write(file, json.dumps(asked | dict.fromkeys(due, now)).encode())  # fmt: skip
        return due
    return {}
