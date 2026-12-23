"""What the landings of a repository made of their sources.

One row for each source commit, whatever it was called. It is written before the root
moves and says which commit the source became. It counts while the root holds that commit,
and Git says whether it does. So a landing that was refused or killed before the root
moved leaves a row that means nothing, and one that was killed after it leaves everything
a later try needs.

A row also says what the landing may remove: the branch and the checkouts, each with its
identity. What is made later under the same name is another thing, and no row speaks of it.

A source can get onto the line in another way, combined with others. Then there is only
the pair: this commit became that one. It is kept apart, because nothing may be removed
or finished for it. `Records.became` answers for both.
"""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Collection, Iterator, Sequence
from dataclasses import asdict, dataclass, field, fields
from typing import Any, cast

from harness_core.leak.repository import oid

# How many rows a repository keeps, about half a kilobyte each. Older ones go, except
# those that somebody can still come back to.
KEPT = 500
# The last landing alone, in the form that every older build reads.
_LAST = "last_apply:"
# What builds before the table wrote: for each branch the last landing and the one before.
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
    # The remote line that the root followed then. Empty where it followed none.
    line: str = ""
    # The item it was landed for, by its own ID. Empty without `--work`.
    work_id: str = ""
    # What it was landed from. Empty for a commit that was named by its ID.
    branch: str = ""
    checkout: str = ""
    # Of the branch. Empty where Git had no log of it, or it is not known.
    identity: str = ""
    # The checkouts of other repositories in the same task folder, with their registrations.
    beside: dict[str, str] = field(default_factory=dict[str, str])


@dataclass(frozen=True)
class Published:
    """A source commit and what stands for it on a line, by whichever way it came there."""

    source_oid: str
    commit: str
    # The commit before the first of its own, and the line it was published on.
    onto: str = ""
    line: str = ""


def _landing(row: object) -> Landing:
    """From a row of the table, or from the list that an earlier build wrote."""
    if isinstance(row, dict):
        given = cast(dict[str, Any], row)
        # What a later build adds is not known here, and changes nothing else.
        found = Landing(**{f.name: given[f.name] for f in _FIELDS if f.name in given})
    elif isinstance(row, list):
        source, commit, oid, *rest = cast(list[Any], row)
        # The oldest records end here, and name their source in one way only.
        told: list[Any] = [*rest, *([source], [], "", "")[len(rest) :]]
        names = list(told[0])
        paths = [name for name in names if os.path.isabs(name)]
        found = Landing(
            *(source, commit, oid, names, list(told[1]), *told[2:4]),
            branch=next((n for n in names if "refs/heads/" + n in names), ""),
            # The task folder of a checkout is named too.
            checkout=max(paths, key=len, default=""),
        )
    else:
        raise ValueError
    texts: list[object] = [*found.names, *found.revisions]
    texts += [*found.beside, *found.beside.values()]
    texts += [x for x in asdict(found).values() if not isinstance(x, list | dict)]
    if not all(isinstance(text, str) for text in texts):
        raise ValueError
    return found


_FIELDS = fields(Landing)


@dataclass
class Records:
    """The landings of one repository. `damaged` says that one could not be read."""

    # By the source commit, the latest first.
    rows: dict[str, Landing] = field(default_factory=dict[str, Landing])
    # What came onto the line without a landing here, the latest first.
    published: list[Published] = field(default_factory=list[Published])
    damaged: bool = False

    @property
    def known(self) -> list[Landing | Published]:
        """Every pair, for `land.plan`: what is on the target already is left out."""
        return [*self.rows.values(), *self.published]

    def became(self, source: str) -> list[str]:
        """What this very commit became, the latest first, whoever wrote it down.

        A later commit of the same branch became none of these. Each counts only while
        Git says that the root, or the line that is asked about, holds it.
        """
        own = [self.rows[source].commit] if source in self.rows else []
        more = (pair.commit for pair in self.published if pair.source_oid == source)
        return list(dict.fromkeys([*own, *more]))

    def of(self, names: Collection[str]) -> Iterator[Landing]:
        """Each landing of a source with one of these names, the latest first."""
        for landing in self.rows.values():
            if not set(names).isdisjoint(landing.names):
                yield landing


def _tables(db: sqlite3.Connection) -> set[str]:
    asked = "SELECT name FROM sqlite_master WHERE type='table'"
    return {str(row[0]) for row in db.execute(asked)}


def _earlier(
    db: sqlite3.Connection, repos: Sequence[str]
) -> dict[str, tuple[list[Landing], list[Landing], bool]]:
    """What earlier builds wrote: the last landing, those of each branch, and any damage."""
    raw = dict(
        db.execute(
            "SELECT key,value FROM meta WHERE key IN (SELECT value FROM json_each(?))",
            (json.dumps([k + r for r in repos for k in (_LAST, _SOURCES)]),),
        ).fetchall()
    )
    found: dict[str, tuple[list[Landing], list[Landing], bool]] = {}
    for repo in repos:
        last: list[Landing] = []
        each: list[Landing] = []
        damaged = False
        try:
            if (text := raw.get(_LAST + repo)) is not None:
                last = [_landing(json.loads(text))]
        except ValueError, TypeError:
            damaged = True
        try:
            if (text := raw.get(_SOURCES + repo)) is not None:
                each = [
                    _landing(row)
                    for rows in json.loads(text).values()
                    for row in reversed(rows)
                ]
        except ValueError, TypeError, AttributeError:
            damaged = True
        found[repo] = last, each[::-1], damaged
    return found


def read(db: sqlite3.Connection, repos: Sequence[str]) -> dict[str, Records]:
    """The records of all these repositories. The number of statements is always the same."""
    found: dict[str, Records] = {repo: Records() for repo in repos}
    rows: list[Any] = []
    tables = _tables(db)
    if "published" in tables:
        for repo, *pair in db.execute(
            "SELECT repo,source_oid,commit_oid,onto_oid,line FROM published"
            " WHERE repo IN (SELECT value FROM json_each(?)) ORDER BY id DESC",
            (json.dumps(list(repos)),),
        ):
            found[repo].published.append(Published(*pair))
    if "landings" in tables:
        rows = db.execute(
            "SELECT repo,row FROM landings"
            " WHERE repo IN (SELECT value FROM json_each(?)) ORDER BY id DESC",
            (json.dumps(list(repos)),),
        ).fetchall()
    written: dict[str, list[Landing]] = {repo: [] for repo in repos}
    for repo, raw in rows:
        try:
            written[repo].append(_landing(json.loads(raw)))
        except ValueError, TypeError:
            found[repo].damaged = True
    for repo, (last, each, damaged) in _earlier(db, repos).items():
        found[repo].damaged |= damaged
        known = written[repo]
        # An older build lands a source again that the root holds already, once the root
        # has moved on. What it wrote about a source that has a row is that empty double.
        told = {landing.source_oid for landing in (*known, *each)}
        first = [landing for landing in last if landing.source_oid not in told]
        for landing in (*first, *known, *each):
            found[repo].rows.setdefault(landing.source_oid, landing)
    return found


def remember(db: sqlite3.Connection, repo: str, landing: Landing) -> None:
    """Write down what a source is about to become. Call it before the root moves.

    What earlier builds wrote for the branches moves into the table with it.
    """
    db.execute(
        "CREATE TABLE IF NOT EXISTS landings(id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " repo TEXT NOT NULL, source_oid TEXT NOT NULL, row TEXT NOT NULL,"
        " UNIQUE(repo, source_oid))"
    )
    last, each, _ = _earlier(db, [repo])[repo]
    # The oldest first. What the table has already is the better row.
    earlier = [[x.source_oid, json.dumps(asdict(x))] for x in (*each[::-1], *last)]
    db.execute(
        "INSERT OR IGNORE INTO landings(repo,source_oid,row)"
        " SELECT ?,json_extract(value,'$[0]'),json_extract(value,'$[1]')"
        " FROM json_each(?) ORDER BY key",
        (repo, json.dumps(earlier)),
    )
    db.execute("DELETE FROM meta WHERE key=?", (_SOURCES + repo,))
    db.execute(
        "INSERT OR REPLACE INTO landings(repo,source_oid,row) VALUES(?,?,?)",
        (repo, landing.source_oid, json.dumps(asdict(landing))),
    )
    first = [landing.source, landing.commit, landing.source_oid, landing.names]
    db.execute(
        "INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)",
        (_LAST + repo, json.dumps(first)),
    )


def publish(db: sqlite3.Connection, repo: str, pairs: Sequence[Published]) -> None:
    """Write down what these source commits became, all at once, the oldest first.

    Call it once the published line holds every one of these commits, and not before.
    It changes no landing, and no right to remove or to finish anything follows from it.
    """
    rows = [
        (oid(x.source_oid), oid(x.commit), x.onto and oid(x.onto), x.line)
        for x in pairs
    ]
    db.execute(
        "CREATE TABLE IF NOT EXISTS published(id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " repo TEXT NOT NULL, source_oid TEXT NOT NULL, commit_oid TEXT NOT NULL,"
        " onto_oid TEXT NOT NULL, line TEXT NOT NULL,"
        " UNIQUE(repo, source_oid, commit_oid))"
    )
    db.execute(
        "INSERT OR IGNORE INTO published(repo,source_oid,commit_oid,onto_oid,line)"
        " SELECT ?,json_extract(value,'$[0]'),json_extract(value,'$[1]'),"
        "json_extract(value,'$[2]'),json_extract(value,'$[3]')"
        " FROM json_each(?) ORDER BY key",
        (repo, json.dumps(rows)),
    )
    db.execute(
        "DELETE FROM published WHERE repo=?1 AND id NOT IN"
        " (SELECT id FROM published WHERE repo=?1 ORDER BY id DESC LIMIT ?2)",
        (repo, KEPT),
    )


def surplus(records: Records) -> list[Landing]:
    """The landings before the latest `KEPT`. The caller says which of them can go."""
    return list(records.rows.values())[KEPT:]


def drop(db: sqlite3.Connection, repo: str, sources: Collection[str]) -> None:
    """Forget these source commits, and every row that cannot be read."""
    unread: list[int] = []
    rows = db.execute("SELECT id,row FROM landings WHERE repo=?", (repo,)).fetchall()
    for at, raw in rows:
        try:
            if _landing(json.loads(raw)).source_oid in sources:
                unread.append(at)
        except ValueError, TypeError:
            unread.append(at)
    db.execute(
        "DELETE FROM landings WHERE id IN (SELECT value FROM json_each(?))",
        (json.dumps(unread),),
    )
