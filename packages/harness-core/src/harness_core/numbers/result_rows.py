"""The work, observed releases and token coverage that may travel with one project's nightly numbers.

Each entry belongs to an existing project. `complete` says whether the sources could be read. A wish can still go unrecorded.
`tokens` says whether T3 counts this project. On days in `gaps`, the ordinary total includes only the usage that was reported.
"""

from collections.abc import Mapping
from datetime import date
from hashlib import sha256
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
    "ways",
    "ways_handin",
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


def file_key(repo: str, name: str) -> str:
    """The same opaque path on the checking machine and the release machine."""
    return sha256((repo + "\0" + name).encode("utf-8", "surrogateescape")).hexdigest()


def _keys(names: list[str]) -> bool:
    return (
        type(names) is list and all(map(_hash, names)) and len(set(names)) == len(names)
    )


def _batch(row: Row) -> bool:
    batch: list[list[Any]] = row["batch"]
    if type(batch) is not list or not batch:
        return False
    commits: set[str] = set()
    paths: set[str] = set()
    for item in batch:
        if type(item) is not list or len(item) != 2:
            return False
        commit, names = item
        if (
            not _revision(row["repo"], commit)
            or commit in commits
            or not _keys(names)
            or not paths.isdisjoint(names)
        ):
            return False
        commits.add(commit)
        paths.update(names)
    return batch[-1][0] == row["revision"]


def _work(row: Row) -> bool:
    files: dict[str, list[str]] = row.get("files", {})
    history: list[Row] = row.get("reopens", [])
    provisional = row["reason"] in ("ways", "ways_handin")
    return (
        ("files" in row) == ("order" in row)
        and ("files" not in row or bool(files) and _hash(row["order"]))
        and type(files) is dict
        and all(OID.fullmatch(k) and v and _keys(v) for k, v in files.items())
        and provisional == ("since" in row)
        and (
            not provisional
            or (
                row["state"] == "unknown"
                and type(row["since"]) is int
                and 0 < row["start"] <= row["since"] <= row["at"]
                and bool(files)
                and files.keys() == row["revisions"].keys()
            )
        )
        and type(history) is list
        and all(
            type(h) is dict
            and h.keys() - {"since"} == {"at", "revisions"}
            and (
                "since" not in h
                or type(h["since"]) is int
                and 0 < row["start"] <= h["since"] <= h["at"]
            )
            and type(h["at"]) is int
            and row["start"] <= h["at"] <= row["at"]
            and type(h["revisions"]) is dict
            and all(
                _revision(k, v) for k, v in cast(dict[str, str], h["revisions"]).items()
            )
            for h in history
        )
    )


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
                row.keys() - {"batch"}
                == {"id", "repo", "revision", "state", "at", "seen"}
                and ("batch" not in row or _batch(row))
                and _revision(row["repo"], row["revision"])
                and row["state"] in _LIVE
                and type(row["seen"]) is int
                and 0 <= row["seen"] <= row["at"]
                and (row["state"] != "live" or row["seen"] > 0)
            )
        revisions = cast(dict[str, str], row.get("revisions"))
        return (
            row.keys() - {"files", "order", "reopens", "since"}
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
            and _work(row)
        )
    except KeyError, TypeError, AttributeError:
        return False


def valid_part(part: Row) -> bool:
    """One project's result data, before it is joined with any other machine's."""
    try:
        return (
            type(part) is dict
            and part.keys() - {"ways"}
            == {"v", "complete", "tokens", "gaps", "work", "live"}
            and type(part["v"]) is int
            and part["v"] == 1
            and type(part["complete"]) is bool
            and type(part["tokens"]) is bool
            and all(type(part[key]) is list for key in ("gaps", "work", "live"))
            and all(date.fromisoformat(day).isoformat() == day for day in part["gaps"])
            and all(valid(one, False) for one in part["work"])
            and all(valid(one, True) for one in part["live"])
            and type(part.get("ways", [])) is list
            and all(
                type(one) is dict
                and one.keys() == {"repo", "revision", "at", "ok"}
                and _revision(one["repo"], one["revision"])
                and type(one["at"]) is int
                and one["at"] > 0
                and type(one["ok"]) is bool
                for one in cast(list[Row], part.get("ways", []))
            )
        )
    except TypeError, ValueError:
        return False


def _belongs(part: Row, project: Row, first: int, end: int, days: set[str]) -> bool:
    repos = set(project["repos"])
    return (
        set(part["gaps"]) <= days
        and all(
            first <= one["at"] < end
            and one["revisions"].keys() <= repos
            and one.get("files", {}).keys() <= repos
            and all(
                first <= h["at"] < end and h["revisions"].keys() <= repos
                for h in one.get("reopens", [])
            )
            for one in part["work"]
        )
        and all(
            first <= one["at"] < end and one["repo"] in repos
            for one in [*part["live"], *part.get("ways", [])]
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
