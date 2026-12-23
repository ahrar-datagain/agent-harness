"""What the landings of a repository made of their sources.

One row for each attempt, written before the root moves: this source commit is about to
become that commit, on this line, for this item. Once the root was seen to hold it, the
same facts are written again as applied. No row is ever changed, and none takes the place
of another. So an attempt that was refused leaves a row that means nothing, and one that
was killed on the way leaves everything that a later try needs.

What a row says of the content counts while the root holds its commit, and Git says
whether it does. For its item it counts only as applied: another item's landing can have
made the very commit that this one failed to bring. Where its commit went is a third
question. An applied row says it. Of another one Git says it: whether the branch that was
about to move has the commit now (`went`). So a landing that was killed right after the
move is known by its line too, also if nobody runs it again.

A row gives no right to remove anything. Only the command that applied a landing removes
its source, by what it saw itself at its start.

A source can get onto the line in another way, combined with others. Then there is only
the pair: this commit became that one. `Records.became` answers for both.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Collection, Iterator, Sequence
from dataclasses import asdict, dataclass, field, fields, replace
from pathlib import Path
from typing import Any, cast

from harness_core import parity
from harness_core.errors import HarnessError
from harness_core.leak.repository import oid

# How many rows a repository keeps, about half a kilobyte each. Older ones go, except
# those that somebody can still come back to.
KEPT = 500
# Off until the combined check keeps its record right. Then nothing reads what it wrote.
CANDIDATE_READY = False
# The last landing alone, in the form that every older version reads and writes.
_LAST = "last_apply:"
_HEADS = "refs/heads/"


@dataclass(frozen=True)
class Landing:
    source: str
    commit: str
    source_oid: str
    names: list[str]
    revisions: list[str] = field(default_factory=list[str])
    # Where the root was put on. The commits from there to `commit` are this landing.
    onto: str = ""
    # The remote line that the root followed then. Empty where it followed none.
    line: str = ""
    # The item it was landed for, by its own ID. Empty without `--work`.
    work_id: str = ""
    # What it was landed from. Empty for a commit that was named by its ID.
    branch: str = ""
    checkout: str = ""
    # Of the branch, to tell a name that was used again. Empty where Git had no log of it.
    identity: str = ""
    # The root was seen to hold it for this very row. Without it nobody knows.
    applied: bool = False
    # The branch of the root that was about to move. Empty where the row does not say it.
    root_branch: str = ""

    @property
    def older(self) -> bool:
        """An older version wrote it. That its line and its item are empty says nothing.

        This version finishes such a landing for an item with an applied row of its own.
        """
        return not self.onto and not self.applied


@dataclass(frozen=True)
class Published:
    """A source commit and what stands for it on a line, by whichever way it came there."""

    source_oid: str
    commit: str
    # The commit before the first of its own, and the line it was published on.
    onto: str = ""
    line: str = ""


_FIELDS = fields(Landing)


def _landing(row: object) -> Landing:
    """From a row of the table, or from the list that an older version writes."""
    if isinstance(row, dict):
        given = cast(dict[str, Any], row)
        # What a later build adds is not known here, and changes nothing else.
        found = Landing(**{f.name: given[f.name] for f in _FIELDS if f.name in given})
    elif isinstance(row, list):
        # The oldest lists end after the third, and name their source in one way only.
        source, commit, source_oid, *rest = cast(list[Any], row)
        found = Landing(source, commit, source_oid, list(rest[0] if rest else [source]))
    else:
        raise ValueError
    texts: list[object] = [*found.names, *found.revisions]
    texts += [x for x in asdict(found).values() if not isinstance(x, list | bool)]
    if not all(isinstance(text, str) for text in texts):
        raise ValueError
    return found


@dataclass
class Records:
    """The landings of one repository. `damaged` says that one could not be read."""

    # Every attempt, the latest first. Whether it counts is for Git to say.
    landed: list[Landing] = field(default_factory=list[Landing])
    # What came onto the line without a landing here, the latest first.
    published: list[Published] = field(default_factory=list[Published])
    damaged: bool = False

    @property
    def known(self) -> list[Landing | Published]:
        """Every pair, for `land.plan`: what is on the target already is left out."""
        return [*self.landed, *self.published]

    def became(self, source: str) -> list[str]:
        """What this very commit became, the latest first, whoever wrote it down.

        A later commit of the same branch became none of these. Each counts only while
        Git says that the root, or the line that is asked about, holds it.
        """
        return list(
            dict.fromkeys(x.commit for x in self.known if x.source_oid == source)
        )

    def for_item(self, item: str) -> Records:
        """What this item may go by: what was applied for it, then what names no item.

        What an older version wrote is among the latter, and can have been for any item. An
        attempt that is not known to have got anywhere is in neither.
        """
        done = [x for x in self.landed if x.applied or x.older]
        own = [x for x in done if item and x.work_id == item]
        free = [x for x in done if not x.work_id]
        return Records([*own, *free], self.published, self.damaged)

    def of(self, names: Collection[str]) -> Iterator[Landing]:
        """Each landing of a source with one of these names, the latest first."""
        for landing in self.landed:
            if not set(names).isdisjoint(landing.names):
                yield landing


class SeveralResults(HarnessError):
    """The root holds several results of one source, and none of them came first."""

    def __init__(self, landing: Landing, commits: Sequence[str]) -> None:
        super().__init__("several_results")
        self.landing, self.commits = landing, list(commits)


def counting(
    repo: Path, head: str, rows: Sequence[Landing], item: str = ""
) -> Landing | None:
    """The one of these attempts that counts: the root holds what it was about to make.

    Of several sources the one of the asked item is meant, or else the latest. Where the
    root holds several results of one source, the first in its history is the landing: an
    older version adds a double after it. Where none is the first, nobody can tell. Three
    questions to Git at most, whatever the number of rows.
    """
    held = parity.reached(repo, head, {x.commit for x in rows})
    rows = [x for x in rows if x.commit in held]
    own = [x for x in rows if item and x.work_id == item]
    if not (meant := next(iter([*own, *rows]), None)):
        return None
    rows = [x for x in rows if x.source_oid == meant.source_oid]
    results = sorted({x.commit for x in rows})
    if results[1:]:
        asked = ("merge-base", "--octopus", *results)
        first = parity.read(repo, *asked, missing=True).decode("ascii").strip()
        if first not in results:
            raise SeveralResults(meant, results)
        rows = [x for x in rows if x.commit == first]
    return next((x for x in rows if x in own), rows[0])


def went(repo: Path, commit: str, rows: Sequence[Landing]) -> list[Landing]:
    """Those of these rows whose landing brought this commit to the line that they name.

    An applied one did. Another one was only about to, and can have been refused, or killed
    before the root moved or right after it. It counts while the branch that it was about to
    move has the commit. Where it does, it is on that line, whoever brought it there. One
    question to Git at most, and none where every attempt has its applied row.
    """
    rows = [x for x in rows if x.commit == commit]
    open_ = [x for x in rows if not x.applied and replace(x, applied=True) not in rows]
    asked = {_HEADS + x.root_branch for x in open_ if x.root_branch}
    having = parity.refs_with(repo, commit, sorted(asked))
    return [
        x
        for x in rows
        if x.applied or (x in open_ and _HEADS + x.root_branch in having)
    ]


def _tables(db: sqlite3.Connection) -> set[str]:
    asked = "SELECT name FROM sqlite_master WHERE type='table'"
    return {str(row[0]) for row in db.execute(asked)}


def read(db: sqlite3.Connection, repos: Sequence[str]) -> dict[str, Records]:
    """The records of all these repositories. The number of statements is always the same."""
    found: dict[str, Records] = {repo: Records() for repo in repos}
    asked = (json.dumps(list(repos)),)
    tables = _tables(db)
    if CANDIDATE_READY and "published" in tables:
        for repo, *pair in db.execute(
            "SELECT repo,source_oid,commit_oid,onto_oid,line FROM published"
            " WHERE repo IN (SELECT value FROM json_each(?)) ORDER BY id DESC",
            asked,
        ):
            found[repo].published.append(Published(*pair))
    rows: list[Any] = []
    # A build between two versions kept one row for each source, in the second one.
    for table in ("landed", "landings"):
        if table in tables:
            rows += db.execute(
                f"SELECT repo,row FROM {table}"
                " WHERE repo IN (SELECT value FROM json_each(?)) ORDER BY id DESC",
                asked,
            ).fetchall()
    # When an older version wrote its one row is not known. The root says if it counts.
    rows += db.execute(
        "SELECT substr(key,?),value FROM meta"
        " WHERE key IN (SELECT ?||value FROM json_each(?))",
        (len(_LAST) + 1, _LAST, *asked),
    ).fetchall()
    for repo, raw in rows:
        records = found[repo]
        try:
            row = _landing(json.loads(raw))
        except ValueError, TypeError:
            records.damaged = True
            continue
        # This version writes the old row too, once it has applied a landing. An attempt
        # that is not known to have got there says nothing about what an older one did.
        if not row.older or not any(
            x.applied and (x.source_oid, x.commit) == (row.source_oid, row.commit)
            for x in records.landed
        ):
            records.landed.append(row)
    return found


def _add(db: sqlite3.Connection, repo: str, landing: Landing) -> None:
    db.execute(
        "INSERT OR IGNORE INTO landed(repo,row) VALUES(?,?)",
        (repo, json.dumps(asdict(landing), sort_keys=True)),
    )


def remember(
    db: sqlite3.Connection, repo: str, landing: Landing, *, newest: bool = False
) -> None:
    """Write down what a source is about to become, before the root moves, or that it did.

    The same facts again are the same row. `newest` says that the root was moved for it
    right now: then it is what an older version is told too. What such a version wrote
    itself moves into the table first.
    """
    db.execute(
        "CREATE TABLE IF NOT EXISTS landed(id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " repo TEXT NOT NULL, row TEXT NOT NULL, UNIQUE(repo, row))"
    )
    if not newest:
        _add(db, repo, landing)
        return
    records = read(db, [repo])[repo]
    if records.landed and records.landed[-1].older:
        _add(db, repo, records.landed[-1])
    _add(db, repo, landing)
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
        " UNIQUE(repo, source_oid, commit_oid, line))"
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
    """The rows before the latest `KEPT`. The caller says which of them can go."""
    return records.landed[KEPT:]


def drop(db: sqlite3.Connection, repo: str, gone: Sequence[Landing]) -> None:
    """Forget these rows, and every one that cannot be read."""
    unread: list[int] = []
    rows = db.execute("SELECT id,row FROM landed WHERE repo=?", (repo,)).fetchall()
    for at, raw in rows:
        try:
            if _landing(json.loads(raw)) in gone:
                unread.append(at)
        except ValueError, TypeError:
            unread.append(at)
    db.execute(
        "DELETE FROM landed WHERE id IN (SELECT value FROM json_each(?))",
        (json.dumps(unread),),
    )
