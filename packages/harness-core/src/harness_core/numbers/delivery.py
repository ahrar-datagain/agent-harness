"""What this machine saw of each release, by repository and exact commit, even where nobody worked here."""

import math
from collections.abc import Mapping
from hashlib import sha256
from pathlib import Path
from typing import Any, cast

from harness_core import files, live, own_changes, paths, who_has
from harness_core.errors import HarnessError
from harness_core.leak.repository import OID

type Row = dict[str, Any]


def _history(
    state: Path, repo: str, first: int, end: int
) -> list[tuple[live.Run, int]]:
    """Read the same snapshot as live.runs without creating its store or changing permissions."""
    if not OID.fullmatch(repo):
        raise HarnessError("live_no_repository")
    path = state / "live" / repo[:16] / "runs.json"
    data = files.read_state(path, base=state, default={"runs": []})
    if not isinstance(data, dict) or not isinstance(rows := data.get("runs"), list):
        raise HarnessError("state_file_invalid", paths=[path])
    found = list[tuple[live.Run, int]]()
    known = live.Run.__dataclass_fields__
    for row in rows:
        if (
            not isinstance(row, dict)
            or not isinstance(row.get("id"), str)
            or not isinstance(row.get("new"), str)
            or not isinstance(row.get("places", {}), dict)
            or not isinstance(row.get("away", {}), dict)
            or not isinstance(row.get("missed", []), list)
            or not isinstance(row.get("notes", []), list)
        ):
            raise HarnessError("state_file_invalid", paths=[path])
        try:
            one = live.Run(**{k: v for k, v in cast(Row, row).items() if k in known})
        except TypeError:
            raise HarnessError("state_file_invalid", paths=[path]) from None
        if (
            not one.id
            or not OID.fullmatch(one.new)
            or len(one.new) != len(repo)
            or any(
                type(t) not in (int, float) or not 0 <= t < math.inf
                for t in (one.at, one.seen_at, one.ended)
            )
        ):
            raise HarnessError("state_file_invalid", paths=[path])
        at = max(one.at, one.seen_at, one.ended)
        if first <= at < end:
            found.append((one, int(at)))
    return found


def _outcome(one: live.Run) -> str:
    """A run can finish LIVE with just one place on the new commit."""
    if one.unsure is not False or not one.ended or one.ended < one.at:
        return "unknown"
    if one.state == live.BACK:
        return "back"
    if one.state in (live.NOT_OUT, live.NO_WAY):
        return "failed"
    if (
        one.state != live.LIVE
        or one.new == one.old
        or not int(one.seen_at)
        or not one.at <= one.seen_at <= one.ended
        or one.new not in one.places.values()
    ):
        return "unknown"
    if one.away or one.missed or any(at != one.new for at in one.places.values()):
        return "partial"
    # An interrupted watch leaves a reason. With several places, one can go
    # back after the last snapshot, leaving only a note. Never parse its words.
    if one.why != "" or (len(one.places) > 1 and one.notes):
        return "unknown"
    return "live"


def collect(
    config: paths.HarnessPaths, repos: Mapping[str, Path], first: int, end: int
) -> list[Row]:
    """Latest evidence in [first, end). A later rollback replaces the same run, keeping its original sighting."""
    found = list[Row]()
    for repo, root in repos.items():
        selected = _history(config.state, repo, first, end)
        if not selected:
            continue
        if own_changes.identity(root) != repo:
            raise HarnessError("live_no_repository")
        names = list(dict.fromkeys(one.new for one, _ in selected))
        # The batch peels tags. Only a commit named by its own full ID counts.
        commits = who_has.commits_of(root, names)
        exact = {name for name, oid in zip(names, commits, strict=True) if name == oid}
        for one, at in selected:
            found.append(
                {
                    "id": sha256(f"{repo}\0{one.new}\0{one.id}".encode()).hexdigest(),
                    "repo": repo,
                    "revision": one.new,
                    "state": _outcome(one) if one.new in exact else "unknown",
                    "at": at,
                    "seen": int(one.seen_at),
                }
            )
    return sorted(found, key=lambda row: (row["at"], row["id"]))
