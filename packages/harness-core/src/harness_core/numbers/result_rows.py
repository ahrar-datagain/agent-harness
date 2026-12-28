"""The work, observed releases and token coverage that may travel with one project's nightly numbers.

Each entry belongs to an existing project. `complete` says whether the sources could be read. A wish can still go unrecorded.
`tokens` says whether T3 counts this project. On days in `gaps`, the ordinary total includes only the usage that was reported.
"""

from collections.abc import Mapping
from datetime import date
from typing import Any, Final, cast

from harness_core.leak.repository import OID

type Row = dict[str, Any]

_WORK: Final = {"accepted", "open", "unknown", "failed", "reopened", "withdrawn"}
_WHY: Final = {
    "ok",
    "handin",
    "scope",
    "close",
    "receipt",
    "tests",
    "review",
    "revision",
    "unverified",
    "rejected",
    "reopened",
    "withdrawn",
    "open",
    "unknown",
}
_LIVE: Final = {"live", "back", "failed", "partial", "unknown"}


def _hash(value: object) -> bool:
    return isinstance(value, str) and len(value) == 64 and bool(OID.fullmatch(value))


def _revision(repo: str, commit: str) -> bool:
    return bool(OID.fullmatch(repo) and OID.fullmatch(commit))


def valid(row: Row, live: bool) -> bool:
    """One release observation or work record. No free text or extra keys pass through."""
    if (
        type(row) is not dict
        or not _hash(row.get("id"))
        or type(row.get("at")) is not int
        or row["at"] <= 0
    ):
        return False
    try:
        if live:
            return (
                row.keys() == {"id", "repo", "revision", "state", "at", "seen"}
                and _revision(row["repo"], row["revision"])
                and row["state"] in _LIVE
                and type(row["seen"]) is int
                and 0 <= row["seen"] <= row["at"]
                and (row["state"] != "live" or row["seen"] > 0)
            )
        revisions = cast(dict[str, str], row.get("revisions"))
        return (
            row.keys()
            == {"scope", "id", "start", "at", "state", "reason", "revisions", "serious"}
            and _hash(row["scope"])
            and type(row["start"]) is int
            and 0 <= row["start"] <= row["at"]
            and type(row["serious"]) is bool
            and row["state"] in _WORK
            and row["reason"] in _WHY
            and (row["state"] == "accepted") == (row["reason"] in ("ok", "handin"))
            and type(revisions) is dict
            and (row["state"] != "accepted" or bool(revisions))
            and all(_revision(repo, commit) for repo, commit in revisions.items())
        )
    except TypeError:
        return False


def valid_part(part: Row) -> bool:
    """One project's result data, before it is joined with any other machine's."""
    try:
        return (
            type(part) is dict
            and part.keys() == {"v", "complete", "tokens", "gaps", "work", "live"}
            and type(part["v"]) is int
            and part["v"] == 1
            and type(part["complete"]) is bool
            and type(part["tokens"]) is bool
            and all(type(part[key]) is list for key in ("gaps", "work", "live"))
            and all(date.fromisoformat(day).isoformat() == day for day in part["gaps"])
            and all(valid(one, False) for one in part["work"])
            and all(valid(one, True) for one in part["live"])
        )
    except TypeError, ValueError:
        return False


def _belongs(part: Row, project: Row, first: int, end: int, days: set[str]) -> bool:
    repos = set(project["repos"])
    return (
        set(part["gaps"]) <= days
        and all(
            first <= one["at"] < end and one["revisions"].keys() <= repos
            for one in part["work"]
        )
        and all(
            first <= one["at"] < end and one["repo"] in repos for one in part["live"]
        )
    )


def checked(results: object, projects: Mapping[str, Row], until: str) -> dict[str, Row]:
    """Keep only known shapes. A missing entry means unknown and never costs another project its numbers."""
    from harness_core.numbers import days

    found: dict[str, Row] = {}
    if not isinstance(results, dict) or not results:
        return found
    try:
        end = int(days.begins(until)) + days.DAY_S
        first = end - days.KEPT * days.DAY_S
        window = {days.day_of(at) for at in range(first, end, days.DAY_S)}
    except ValueError, TypeError, OverflowError, OSError:
        return found
    for key, row in cast(dict[str, Row], results).items():
        try:
            if valid_part(row) and _belongs(row, projects[key], first, end, window):
                found[key] = row
        except KeyError, TypeError:
            # Nothing can be attributed to a missing or damaged project.
            continue
    return found
