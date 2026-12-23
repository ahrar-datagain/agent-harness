"""The other machines this one may use, for which checkouts, and how the trips there have ended.

The settings stay on this machine. What another machine gives to runs is in its own `[room]`.
"""

import re
import shutil
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Final, cast

from harness_core import content, host, paths, telemetry
from harness_core.actor import current_actor
from harness_core.errors import HarnessError
from harness_core.run_service import Outcome
from harness_core.trip import Machine

NAME: Final = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
HERE: Final = "here"
_TEXTS: Final = ("ssh", "folder", "python", "uv")
# No question for a password, nothing of this machine lent to the other one, and a dead line is noticed.
_SSH: Final = (
    "ssh",
    "-T",
    "-oBatchMode=yes",
    "-oConnectTimeout=15",
    "-oServerAliveInterval=10",
    "-oServerAliveCountMax=3",
    "-oForwardAgent=no",
    "-oForwardX11=no",
    "-oClearAllForwardings=yes",
    "-oPermitLocalCommand=no",
    "-oControlPath=none",
    "--",
)


def load(config: paths.HarnessPaths) -> dict[str, Mapping[str, Any]]:
    """Read every `[machines.NAME]` in host.toml. A wrong one is refused by name."""
    found = host.settings(config).get("machines", {})
    if not isinstance(found, dict):
        raise HarnessError("machine_settings_invalid", detail={"key": "machines"})
    machines = cast(dict[str, Any], found)
    for name, row in machines.items():
        if not NAME.fullmatch(name) or name == HERE or not isinstance(row, dict):
            raise HarnessError("machine_settings_invalid", detail={"key": "name"})
        values = cast(dict[str, Any], row)
        wrong = values.keys() ^ {*_TEXTS, "checkouts"}
        wrong |= {
            key
            for key in _TEXTS
            if type(values.get(key)) is not str
            or not values[key]
            or not values[key].isprintable()
        }
        folders = values.get("checkouts")
        if not isinstance(folders, list) or not all(
            type(item) is str and item.startswith(("/", "~/")) and item.isprintable()
            for item in cast(list[object], folders)
        ):
            wrong.add("checkouts")
        if wrong:
            key = min(wrong & {*_TEXTS, "checkouts"}, default="unknown_setting")
            raise HarnessError(
                "machine_settings_invalid", detail={"machine": name, "key": key}
            )
    return machines


def reach(row: Mapping[str, Any]) -> Machine:
    return Machine((*_SSH, row["ssh"]), row["python"], row["uv"], row["folder"])


def for_checkout(config: paths.HarnessPaths, name: str, repo: Path) -> Machine:
    """The machine of this name, if this checkout may go there. All its worktrees may.

    It is known by its folder. The address of a remote is no proof: anyone can change it in a clone. This machine
    needs no permission: what goes `here` does not leave it.
    """
    if name == HERE:
        uv = shutil.which("uv") or "uv"
        return Machine(("sh", "-c"), sys.executable, uv, str(config.state / "trips"))
    row = load(config).get(name)
    if row is None:
        raise HarnessError("machine_unknown")
    listed = {
        (Path(item.replace("~", str(config.home), 1)) / ".git").resolve()
        for item in row["checkouts"]
    }
    if content.common(repo) not in listed:
        raise HarnessError("machine_not_for_this_checkout", detail={"machine": name})
    return reach(row)


def note(config: paths.HarnessPaths, repo: Path, done: Outcome) -> None:
    """Count how a trip to another machine ended. The reasons say whether runs are lost often enough to do something about it."""
    how = f"{done.outcome}:{done.reason}" if done.reason else done.outcome
    good = done.outcome == "finished"
    telemetry.record(config, repo, current_actor(), "trip", ok=good, rule=how)


def ends(config: paths.HarnessPaths) -> dict[str, int]:
    """How the trips of the last 30 days ended, the most frequent first."""
    with telemetry.open_db(config) as conn:
        if conn is None:
            return {}
        rows = conn.execute(
            "SELECT rule, COUNT(*) FROM events WHERE kind = 'trip' GROUP BY rule ORDER BY 2 DESC, 1"
        ).fetchall()
    return {row[0]: row[1] for row in rows}
