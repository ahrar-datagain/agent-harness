import json
import time
from collections.abc import Callable, Mapping
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from typing import Any, Final, cast

from harness_core import disk, disk_cleaners, files, paths
from harness_core.errors import HarnessError, render
from harness_core.user_timer import Timer, folder

__all__ = ["HOURLY", "alarm", "heard", "looked", "told"]

_ERRORS: Final = (OSError, HarnessError, ValueError, KeyError, TypeError)
TOLD_S: Final = disk.DAY
HOURLY: Final = Timer(
    "disk", "# Written by `harness disk hourly`. A change here is overwritten."
)


def looked(said: Mapping[str, Any], now: float) -> float:
    if said["looks"]:
        return said["looks"][-1]["at"]
    present = HOURLY.present()
    kept = min((row[0] for row in said["free"]), default=now)
    return max(((folder() / name).stat().st_mtime for name in present), default=kept)


def _full(config: paths.HarnessPaths, now: float) -> dict[str, str]:
    said: dict[str, Any] = {"free": [], "looks": []}
    with suppress(*_ERRORS):
        said = disk.read(config)
    with suppress(*_ERRORS):
        return disk.alarm(config, said, now)
    return {}


def alarm(config: paths.HarnessPaths, now: float, *, alone: bool = False) -> str:
    full = _full(config, now)
    known: Mapping[str, float] = {} if alone else _known(config, now, full)
    return " ".join(why for name, why in full.items() if name not in known)


def _told_file(config: paths.HarnessPaths) -> Path:
    return disk.folder(config) / "told.json"


def _known(
    config: paths.HarnessPaths, now: float, full: Mapping[str, str]
) -> Mapping[str, float]:
    file = _told_file(config)
    with suppress(*_ERRORS):
        said = dict[str, float](cast(Any, files.read_state(file)))
        known = {name: at for name, at in said.items() if name in full and at <= now}
        if known != said:
            files.atomic_write(file, json.dumps(known).encode(), durable=False)
        return {name: at for name, at in known.items() if now - at < TOLD_S}
    return {}


def heard(config: paths.HarnessPaths, text: str, now: float | None = None) -> None:
    if disk.ASKS not in text:
        return
    now = time.time() if now is None else now
    with suppress(*_ERRORS):
        files.ensure_private_dir(disk.folder(config))
        said = dict.fromkeys(_full(config, now), now)
        file = _told_file(config)
        files.atomic_write(file, json.dumps(said).encode(), durable=False)


def told(
    config: paths.HarnessPaths, now: float | None = None, *, keep: bool = True
) -> str:
    now = time.time() if now is None else now
    wrong: list[str] = []

    def ask[T](what: Callable[[], T], nothing: T) -> T:
        try:
            return what()
        except _ERRORS as exc:
            wrong.append(f"Not all of it can be read: {render(exc)}.")
            return nothing

    nothing: dict[str, Any] = {"free": [], "looks": []}
    said = ask(lambda: disk.read(config), nothing)
    found = [ask(lambda: disk.line(config, said, now, keep=keep), "")]
    if idle := ask(lambda: disk_cleaners.trouble(config, now), []):
        more = f" and {len(idle) - 1} more like it" if len(idle) > 1 else ""
        found.append(f"A clean-up needs somebody: {idle[0]}{more}.")
    found.append(ask(lambda: _late(said, now), ""))
    text = " ".join(filter(None, [*found, *wrong]))
    return f"Disk: {text}" if text else ""


def _late(said: Mapping[str, Any], now: float) -> str:
    since = looked(said, now)
    if now - since <= disk.LATE_S or not HOURLY.present():
        return ""
    return (
        f"The look every night has not come since {datetime.fromtimestamp(since):%-d %b}. "
        "`harness disk hourly` says how its timer stands."
    )
