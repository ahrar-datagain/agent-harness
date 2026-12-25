"""How long something usually takes: a check, a reading, an installation. From the record, and never from a guess.

Whoever sees the end of such work calls `took`, once. Whoever has to say when something will be there, or that it is late,
asks `usual`. Below a few ends nobody knows it, and then the answer is nothing instead of a number that looks like one.

It lies beside the other counts of this machine (`telemetry`) and is kept for 30 days, however many of those there are.
Only work that has finished says how long it takes: one that was stopped or has failed was over sooner, or later, for
another reason."""

import sqlite3
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from harness_core import paths, radar, telemetry
from harness_core.errors import HarnessError

LEAST: Final = 5
"""Fewer ends than this say nothing."""
LAST: Final = 50
"""So many of the last ones count. What a check took before it was made faster doesn't help."""
LONGEST: Final = 30 * 86_400
"""Nothing takes longer than its record is kept, so more seconds than this are a mistake."""

ASK: Final = """
    SELECT duration_ms / 1000 FROM events INDEXED BY events_kind_ts
     WHERE kind = ? AND ok = 1 AND rule = ? AND path = ? AND (? = '' OR workspace_id = ?)
     ORDER BY ts DESC, id DESC LIMIT ?
"""


@dataclass(frozen=True)
class Usual:
    """In seconds: half of them were finished within `half`, nine of ten within `most`. And how many there were."""

    half: float
    most: float
    count: int


def took(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: radar.Actor,
    kind: str,
    name: str,
    seconds: float,
    *,
    finished: bool = True,
) -> None:
    """Something has ended. If the store can't be written it is lost, like every count, and nobody hears of it.

    It waits up to two seconds for somebody else who writes. So a command calls it at its end, and no hook does."""
    if not 0 <= seconds <= LONGEST:
        return
    with suppress(HarnessError, OSError):
        telemetry.record(
            *(config, _project(workspace, config), actor, telemetry.TOOK),
            ok=finished,
            duration_ms=seconds * 1000,
            rule=kind,
            path=name,
        )


def _project(workspace: Path, config: paths.HarnessPaths) -> Path:
    """The same for each repository of a project, and for each of their checkouts, also for one that lies elsewhere."""
    try:
        main = radar.canonical_workspace(workspace)
        return radar.resolve_workspace(main, config=config)
    except HarnessError, OSError:
        return workspace


def usual(
    kind: str,
    name: str = "",
    *,
    workspace: Path | None = None,
    config: paths.HarnessPaths | None = None,
) -> Usual | None:
    """What the last ones of exactly this name took. The whole check says nothing of a quick one, nor the other way round.

    Name the workspace where it matters: a check of one project says nothing of that of another."""
    config = config or paths.resolve()
    try:
        where = radar.workspace_id(_project(workspace, config)) if workspace else ""
        with telemetry.open_db(config, timeout=0.2) as db:
            if db is None:
                return None
            asked = telemetry.TOOK, kind, name, where, where, LAST
            took_ = sorted(float(row[0]) for row in db.execute(ASK, asked))
    except HarnessError, OSError, sqlite3.Error:
        return None
    if (count := len(took_)) < LEAST:
        return None
    half, most = (took_[-(-count * part // 10) - 1] for part in (5, 9))
    return Usual(half, most, count)


def _long(seconds: float) -> str:
    """As exact as somebody needs who waits for it."""
    if round(seconds) < 60:
        return f"{round(seconds)} s"
    minutes = round(seconds / 60)
    return f"{minutes} min" if minutes < 60 else f"{minutes // 60} h {minutes % 60} min"


def words(found: Usual | None) -> str:
    """For people: ``half within 13 min, nine of ten within 15 min (the last 12)``."""
    if not found:
        return "no record of how long this takes"
    return f"half within {_long(found.half)}, nine of ten within {_long(found.most)} (the last {found.count})"
