"""What the landings of a repository made of their sources.

A record is written before the root moves and says only which commit a source became. It
counts while the root holds that commit, and Git says whether it does. So a landing that
was refused or killed before the root moved leaves a record that means nothing, and one
that was killed after it leaves everything a later try needs.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Collection, Iterator, Sequence
from dataclasses import dataclass, field
from typing import Any, cast

# The last landing alone, in the form that every older build reads.
_LAST = "last_apply:"
# For each local branch the landing it had last, and the one before it: that is the one
# that counts when the last never reached the root.
_SOURCES = "landed_sources:"


@dataclass(frozen=True)
class Landing:
    source: str
    commit: str
    source_oid: str
    names: list[str]
    revisions: list[str] = field(default_factory=list[str])
    # Of the checkout it was landed from. Empty when there was none, or it is not known.
    registration: str = ""
    # Where the root was put on. The commits from there to `commit` are this landing.
    onto: str = ""

    def row(self) -> list[object]:
        """An older build reads the first four and leaves the rest."""
        return [
            *(self.source, self.commit, self.source_oid, self.names),
            *(self.revisions, self.registration, self.onto),
        ]


def _landing(row: object) -> Landing:
    if not isinstance(row, list):
        raise ValueError
    source, commit, oid, *rest = cast(list[Any], row)
    # The oldest records end here, and name their source in one way only.
    told: list[Any] = [*rest, *([source], [], "", "")[len(rest) :]]
    names, revisions, *more = told[:4]
    found = Landing(source, commit, oid, list(names), list(revisions), *more)
    if not all(
        isinstance(text, str)
        for text in (source, commit, oid, *more, *found.names, *found.revisions)
    ):
        raise ValueError
    return found


@dataclass
class Records:
    """The records of one repository. `damaged` says that one could not be read."""

    sources: dict[str, list[Landing]] = field(default_factory=dict[str, list[Landing]])
    last: Landing | None = None
    damaged: bool = False

    def of(self, names: Collection[str]) -> Iterator[Landing]:
        """Each landing of a source with one of these names, the latest first."""
        seen: set[str] = set()
        # An older build writes only the last one, so where that is about this source
        # nothing is later.
        for landing in [
            *([self.last] if self.last else []),
            *(landing for rows in self.sources.values() for landing in rows),
        ]:
            if landing.commit not in seen and not set(names).isdisjoint(landing.names):
                seen.add(landing.commit)
                yield landing


def read(db: sqlite3.Connection, repos: Sequence[str]) -> dict[str, Records]:
    """The records of all these repositories, in one statement."""
    found = {repo: Records() for repo in repos}
    for key, raw in db.execute(
        "SELECT key,value FROM meta WHERE key IN (SELECT value FROM json_each(?))",
        (json.dumps([kind + repo for repo in repos for kind in (_SOURCES, _LAST)]),),
    ):
        kind = _LAST if key.startswith(_LAST) else _SOURCES
        records = found[key.removeprefix(kind)]
        try:
            value: Any = json.loads(raw)
            if kind == _LAST:
                records.last = _landing(value)
            else:
                records.sources = {
                    name: [_landing(row) for row in rows]
                    for name, rows in value.items()
                }
        except ValueError, TypeError, AttributeError:
            records.damaged = True
    return found


def remember(
    db: sqlite3.Connection,
    repo: str,
    landing: Landing,
    *,
    branch: str,
    branches: Collection[str],
    before: Landing | None,
) -> None:
    """Write down what a source is about to become. Call it before the root moves.

    Only the local branches there are now keep a record, so the records are never more
    than the branches. A source that is not a branch, such as a commit ID, is in the last
    record alone.
    """
    rows = {
        name: landings
        for name, landings in read(db, [repo])[repo].sources.items()
        if name in branches
    }
    if branch:
        rows[branch] = [landing, *([before] if before else [])]
    _write(db, repo, rows)
    db.execute(
        "INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)",
        (_LAST + repo, json.dumps(landing.row())),
    )


def forget(db: sqlite3.Connection, repo: str, branch: str) -> None:
    """Drop what a branch became: what goes by its name now is something else."""
    records = read(db, [repo])[repo]
    _write(db, repo, {n: rows for n, rows in records.sources.items() if n != branch})
    if records.last and branch in records.last.names:
        db.execute("DELETE FROM meta WHERE key=?", (_LAST + repo,))


def _write(db: sqlite3.Connection, repo: str, rows: dict[str, list[Landing]]) -> None:
    db.execute(
        "INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)",
        (
            _SOURCES + repo,
            json.dumps({n: [x.row() for x in found] for n, found in rows.items()}),
        ),
    )
