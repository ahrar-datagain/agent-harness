"""What the programs that clean up say of themselves, and when one of them needs somebody.

A cleaner that does nothing looks exactly like one that has nothing to do. So each says after every run what it has removed,
what it could still remove, and why it must not. One that says nothing any more is missed. One that finds nothing to remove is
well, however long that lasts."""

import re
from collections.abc import Mapping
from datetime import datetime
from typing import Any, Final, cast

from harness_core import disk, files, paths
from harness_core.errors import HarnessError

__all__ = ["amount", "read", "report", "retire", "trouble"]

NAME: Final = re.compile(r"[a-z0-9][a-z0-9._-]{0,39}")
MOST: Final = 50
_PATIENCE: Final = 3
"""A cleaner may miss a run or two, and what it may not remove today it may remove tomorrow."""
_UNITS: Final = {
    "": 1,
    "B": 1,
    "KB": 1 << 10,
    "MB": 1 << 20,
    "GB": 1 << 30,
    "TB": 1 << 40,
}


def amount(text: str) -> int:
    """A size as people and programs write it: 1536, 300MB, 1.5 GB."""
    found = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([KMGT]?B)?", text.strip().upper())
    if not found:
        raise HarnessError("disk_size_invalid")
    return round(float(found[1]) * _UNITS[found[2] or ""])


def _file(config: paths.HarnessPaths) -> Any:
    return disk.folder(config) / "cleaners.json"


def read(config: paths.HarnessPaths) -> dict[str, dict[str, Any]]:
    return cast(dict[str, dict[str, Any]], files.read_state(_file(config)))


def report(
    config: paths.HarnessPaths,
    name: str,
    now: float,
    *,
    every: float,
    removed: int = 0,
    could: int = 0,
    refused: str = "",
) -> None:
    """Keep what a cleaner says at the end of a run. `could` is what it left, though its rules would let it go."""
    if not NAME.fullmatch(name) or not every > 0:
        raise HarnessError("disk_cleaner_invalid")
    why = " ".join(refused.split())
    why = f"{why[:199]}…" if len(why) > 200 else why

    def keep(said: Any) -> Any:
        """`refused_since` and `idle_since` say since when it goes on as now: that it must not, and that it leaves much of what
        it could remove. To remove a little of that each day changes nothing."""
        if name not in said and len(said) >= MOST:
            raise HarnessError("disk_cleaner_too_many")
        old = said.get(name, {})
        row = {"at": now, "every": every, "removed": removed, "could": could}
        row |= {"refused": why, "refused_since": 0.0, "idle_since": 0.0}
        if why:
            row["refused_since"] = min(old.get("refused_since") or now, now)
        if could >= disk.GB and removed < min(disk.GB, could / 10):
            row["idle_since"] = min(old.get("idle_since") or now, now)
        row["removed_at"] = now if removed else old.get("removed_at", 0.0)
        return {**said, name: row}

    files.ensure_private_dir(disk.folder(config))
    files.update_state(_file(config), keep)


def retire(config: paths.HarnessPaths, name: str) -> bool:
    """A cleaner that is gone is missed no more. Returns whether it was known."""
    known = name in read(config)

    def without(said: Any) -> Any:
        return {key: row for key, row in said.items() if key != name}

    if known:
        files.update_state(_file(config), without)
    return known


def _ago(seconds: float) -> str:
    for unit, name in (disk.DAY, "days"), (disk.HOUR, "hours"):
        if seconds >= 1.5 * unit:
            return f"{seconds / unit:.0f} {name}"
    minutes = max(1, round(seconds / 60))
    return f"{minutes} minute{'s'[: minutes > 1]}"


def _day(at: float) -> str:
    return f"{datetime.fromtimestamp(at):%-d %b}"


def _wrong(name: str, row: Mapping[str, Any], now: float) -> str:
    patience = max(_PATIENCE * row["every"], disk.DAY)
    if now - row["at"] > patience:
        return f"{name} has not reported since {_day(row['at'])}, and it should every {_ago(row['every'])}"
    if row["refused"] and now - row["refused_since"] >= patience:
        return f"{name} has refused to work since {_day(row['refused_since'])}: {row['refused']}"
    if row["idle_since"] and now - row["idle_since"] >= patience:
        return (
            f"{name} has left what its rules would let go since {_day(row['idle_since'])}, "
            f"about {disk.gb(row['could'])} GB"
        )
    return ""


def trouble(config: paths.HarnessPaths, now: float) -> list[str]:
    """One sentence for each cleaner that somebody has to look at."""
    rows = sorted(read(config).items())
    return [text for name, row in rows if (text := _wrong(name, row, now))]
