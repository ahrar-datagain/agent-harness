import sqlite3
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from harness_core import paths, radar, telemetry
from harness_core.errors import HarnessError

LEAST: Final = 5
LAST: Final = 50
LONGEST: Final = 30 * 86_400

ASK: Final = """
    SELECT duration_ms / 1000 FROM events INDEXED BY events_kind_ts
     WHERE kind = ? AND ok = 1 AND rule = ? AND path = ? AND (? = '' OR workspace_id = ?)
     ORDER BY ts DESC, id DESC LIMIT ?
"""


@dataclass(frozen=True)
class Usual:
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
    try:
        main = radar.canonical_workspace(workspace)
        return radar.resolve_workspace(main)
    except HarnessError, OSError:
        return workspace


def usual(
    kind: str,
    name: str = "",
    *,
    workspace: Path | None = None,
    config: paths.HarnessPaths | None = None,
) -> Usual | None:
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
    if round(seconds) < 60:
        return f"{round(seconds)} s"
    minutes = round(seconds / 60)
    return f"{minutes} min" if minutes < 60 else f"{minutes // 60} h {minutes % 60} min"


def words(found: Usual | None) -> str:
    if not found:
        return "no record of how long this takes"
    return f"half within {_long(found.half)}, nine of ten within {_long(found.most)} (the last {found.count})"
