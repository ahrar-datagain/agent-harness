"""How much of each account is used, when T3 has read that, and to have T3 read it again.

T3 repeats a reading by itself only while a client says that somebody uses it (`leaseMayRunScopedWork` in its program). With all of
them away the last number stays, and it says nothing after a while: on 26 December 2026 it said 32 % for Claude, and it was 62 %."""

import json
import time
from collections.abc import Collection
from contextlib import suppress
from datetime import datetime
from typing import Any, Final

from harness_core import files, paths
from harness_core.catalog import Catalog
from harness_core.errors import HarnessError

PROVIDERS: Final = ("claudeAgent", "codex", "antigravity")
OLD_S: Final = 1800
AGAIN_S: Final = 300
"""So often at most T3 is asked on one machine, as often as it does it by itself."""
_WAITS_S: Final = 10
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


def fresh(config: paths.HarnessPaths, catalog: Catalog) -> Catalog:
    """What T3 knows now, after it has read again whatever is older than half an hour. T3 does that with its own sign-ins, as it
    does while somebody uses it. If it can't, the old number stands there, and nobody takes that for room."""
    now = catalog.now.timestamp()
    old = {one: at for one in catalog.ready() if one in PROVIDERS and now - (at := read_at(catalog, one)) > OLD_S}  # fmt: skip
    if not old or not _first(config, now):
        return catalog
    from harness_core import move_t3

    try:
        move_t3.read_limits(old)
    except move_t3.Changed, move_t3.Refused, move_t3.Lost:
        return catalog
    # It answers before the number stands in its file.
    until = time.monotonic() + _WAITS_S
    while True:
        catalog = Catalog(home=catalog.home)
        if all(read_at(catalog, one) > at for one, at in old.items()) or time.monotonic() > until:  # fmt: skip
            return catalog
        time.sleep(0.5)


def _first(config: paths.HarnessPaths, now: float) -> bool:
    """Whether nobody here has asked in the last minutes. Two may look at the same moment."""
    file = config.ensure_state_dir(config.state) / _FILE
    with (
        suppress(HarnessError),
        files.exclusive_lock(file.with_suffix(".lock"), timeout_s=0),
    ):
        last = files.read_state(file, default=0)
        if not isinstance(last, (int, float)) or not 0 <= now - last < AGAIN_S:
            files.atomic_write(file, json.dumps(now).encode())
            return True
    return False
