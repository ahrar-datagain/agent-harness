"""What the landings of a repository made of their sources.

One row for each attempt, written before the root moves: this source commit is about to
become that commit, on this line, for this item. Once the root was seen to hold it, the
same facts are written again as applied. No row is ever changed, and none takes the place
of another. So an attempt that was refused leaves a row that means nothing, and one that
was killed on the way leaves everything that a later try needs.

So a row says three things, and each has a proof of its own. What it says of the content
counts while the root holds its commit, and Git says whether it does. For its item it
counts only once it is known to have landed: another item's landing can have brought the
very commit that this one failed to bring. Where its commit is, is the third thing. An
applied row says it, and of an attempt Git says it: whether the branch that was about to
move has the commit now, whoever brought it (`went`).

`Records.landed` has what is known to have landed, and is what a reader takes. That is each
applied row, and what an older version left. Whoever has to know of a landing that was cut
off right after the move asks Git too (`settled`). The other attempts are in
`Records.begun`, for who asks by that name what a commit contains or where it is.

A row gives no right to remove anything. Only the command that applied a landing removes
its source, by what it saw itself at its start.

A source can get onto the line in another way, combined with others. Then there is only
the pair: this commit became that one. `Records.became` answers for both.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from collections.abc import Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, fields, replace
from pathlib import Path
from typing import Any, cast

from harness_core import damaged_names, parity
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
    # The second in which it was written down first. That is beside the row, so the same facts
    # again are still the same row. Zero where an older version wrote it.
    at: int = field(default=0, compare=False)

    @property
    def older(self) -> bool:
        """An older version wrote it. That its line and its item are empty says nothing.

        This version finishes such a landing for an item with an applied row of its own.
        """
        return not self.onto and not self.applied


@dataclass(frozen=True)
class Published:
    """Evidence for exactly one source commit, never its omitted ancestors."""

    source_oid: str
    commit: str
    # The commit before the first of its own, and the line it was published on.
    onto: str = ""
    line: str = ""


def coverage(order: Sequence[str], rows: Sequence[Landing | Published]) -> set[str]:
    """Only a landing on the target proves a prefix. A publication proves one ID."""
    whole = {row.source_oid for row in rows if isinstance(row, Landing)}
    end = max((i + 1 for i, commit in enumerate(order) if commit in whole), default=0)
    return {*order[:end], *(row.source_oid for row in rows)}


def gap(order: Sequence[str], known: Collection[str]) -> list[str]:
    """The unproven commits before the last proven one, in source order."""
    end = max((i for i, commit in enumerate(order) if commit in known), default=0)
    return [commit for commit in order[:end] if commit not in known]


_FACTS = [f.name for f in fields(Landing) if f.compare]


def _facts(landing: Landing) -> dict[str, Any]:
    return {name: getattr(landing, name) for name in _FACTS}


def _landing(row: object) -> Landing:
    """From a row of the table, or from the list that an older version writes."""
    if isinstance(row, dict):
        given = cast(dict[str, Any], row)
        # What a later build adds is not known here, and changes nothing else.
        found = Landing(**{name: given[name] for name in _FACTS if name in given})
    elif isinstance(row, list):
        # The oldest lists end after the third, and name their source in one way only.
        source, commit, source_oid, *rest = cast(list[Any], row)
        found = Landing(source, commit, source_oid, list(rest[0] if rest else [source]))
    else:
        raise ValueError
    texts: list[object] = [*found.names, *found.revisions]
    texts += [x for x in _facts(found).values() if not isinstance(x, list | bool)]
    if not all(isinstance(text, str) for text in texts):
        raise ValueError
    return found


@dataclass
class Records:
    """The landings of one repository. `damaged` says that one could not be read."""

    # What is known to have landed, the latest first. Git says whether the root holds it.
    landed: list[Landing] = field(default_factory=list[Landing])
    # What came onto the line without a landing here, the latest first.
    published: list[Published] = field(default_factory=list[Published])
    damaged: bool = False
    # Every row, the latest first: the landings, and the attempts of which nothing is
    # known. It says what a commit was made of, and never that anybody landed it.
    begun: list[Landing] = field(default_factory=list[Landing])

    @property
    def made(self) -> list[Landing | Published]:
        """Every pair, for `land.plan`: what the target holds already is left out."""
        return [*self.begun, *self.published]

    def became(self, source: str) -> list[str]:
        """What this very commit became, the latest first, whoever brought it there.

        A later commit of the same branch became none of these. Each counts only while
        Git says that the root, or the line that is asked about, holds it.
        """
        pairs: list[Landing | Published] = [*self.landed, *self.published]
        return list(dict.fromkeys(x.commit for x in pairs if x.source_oid == source))

    def for_item(self, item: str) -> Records:
        """What this item may go by: what was landed for it, then what names no item.

        What an older version wrote is among the latter, and can have been for any item.
        """
        own = [x for x in self.landed if item and x.work_id == item]
        free = [x for x in self.landed if not x.work_id]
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


def went(repo: Path, rows: Sequence[Landing]) -> list[Landing]:
    """Those of these rows whose commit is known to be on the line that they name.

    An applied one says it. Another one was only about to move the root, and can have been
    refused, or cut off on the way: Git says whether that branch has the commit now, and
    not who brought it. One question for the branches, and two for each that is still
    there. None where every attempt has its applied row.
    """

    def fact(x: Landing) -> tuple[str, ...]:
        return x.source_oid, x.commit, x.onto, x.line, x.work_id, x.root_branch

    done = {fact(x) for x in rows if x.applied}
    open_ = [x for x in rows if x.root_branch and fact(x) not in done]
    held: dict[str, set[str]] = {}
    if asked := {_HEADS + x.root_branch for x in open_}:
        listed = ("for-each-ref", "--format=%(refname) %(objectname)", *sorted(asked))
        warned: list[str] = []
        said = os.fsdecode(parity.read(repo, *listed, warned=warned)).splitlines()
        tips = {ref: tip for ref, _, tip in (row.rpartition(" ") for row in said)}
        if missing := asked - tips.keys():
            broken = damaged_names.ways(repo, warned, tips, decides=True)
            for ref in (*sorted(missing), damaged_names.REST):
                if ref in broken:
                    # Nobody can say whether it has the commit.
                    raise parity.Damaged(broken[ref])
        for ref, tip in tips.items():
            # A name is also taken for the folder of longer ones.
            if ref in asked:
                mine = {x.commit for x in open_ if _HEADS + x.root_branch == ref}
                held[ref] = parity.reached(repo, tip, mine)
    return [
        x
        for x in rows
        if x.applied
        or (fact(x) not in done and x.commit in held.get(_HEADS + x.root_branch, ()))
    ]


def settled(repo: Path, records: Records) -> Records:
    """The same records, with every landing that was cut off among the landed ones.

    A landing that replays its source makes a commit that nobody else has. Where the branch
    has it, that landing got there, and stands here as applied. A source that comes in as
    it is can have been brought by anybody, also after its own landing was refused. So its
    attempt says where the commit is (`went`), and nothing of its item. Where Git cannot
    say, this raises: that is no "no".
    """
    made = [x for x in records.begun if x.applied or x.commit != x.source_oid]
    cut = {id(x) for x in went(repo, made) if not x.applied}
    if not cut:
        return records
    landed = [
        replace(x, applied=True) if id(x) in cut else x
        for x in records.begun
        if x.applied or x.older or id(x) in cut
    ]
    return replace(records, landed=landed)


def _tables(db: sqlite3.Connection) -> set[str]:
    asked = "SELECT name FROM sqlite_master WHERE type='table'"
    return {str(row[0]) for row in db.execute(asked)}


def _timed(db: sqlite3.Connection) -> bool:
    """Whether the table has the time of each row. One that an older version made does not."""
    return any(row[1] == "at" for row in db.execute("PRAGMA table_info(landed)"))


def publication_heads(
    db: sqlite3.Connection, repos: Sequence[str]
) -> dict[str, set[str]]:
    """Only the retained result IDs are needed before the ancestry walk."""
    heads: dict[str, set[str]] = {}
    if CANDIDATE_READY and "published" in _tables(db):
        for repo, commit in db.execute(
            "SELECT DISTINCT repo,commit_oid FROM published WHERE repo IN (SELECT value FROM json_each(?))",
            (json.dumps(list(repos)),),
        ):
            heads.setdefault(repo, set()).add(oid(commit))
    return heads


def publications(
    db: sqlite3.Connection, sources: Mapping[str, Collection[str]]
) -> dict[str, list[Published]]:
    """Use the (repo,source_oid) index for all requested IDs in one query."""
    found: dict[str, list[Published]] = {}
    if not sources or not CANDIDATE_READY or "published" not in _tables(db):
        return found
    wanted = [(repo, commit) for repo, ids in sources.items() for commit in set(ids)]
    for repo, *pair in db.execute(
        "SELECT p.repo,p.source_oid,p.commit_oid,p.onto_oid,p.line FROM json_each(?) AS wanted "
        "CROSS JOIN published AS p ON p.repo=json_extract(wanted.value,'$[0]') "
        "AND p.source_oid=json_extract(wanted.value,'$[1]') ORDER BY p.id DESC",
        (json.dumps(wanted),),
    ):
        found.setdefault(repo, []).append(Published(*pair))
    return found


def read(
    db: sqlite3.Connection,
    repos: Sequence[str],
    *,
    sources: Mapping[str, Collection[str]] | None = None,
) -> dict[str, Records]:
    """The records of all these repositories. The number of statements is always the same."""
    found: dict[str, Records] = {repo: Records() for repo in repos}
    asked = (json.dumps(list(repos)),)
    tables = _tables(db)
    if sources is not None:
        for repo, rows_for_repo in publications(db, sources).items():
            if repo in found:
                found[repo].published = rows_for_repo
    elif CANDIDATE_READY and "published" in tables:
        for repo, *pair in db.execute(
            "SELECT repo,source_oid,commit_oid,onto_oid,line FROM published"
            " WHERE repo IN (SELECT value FROM json_each(?)) ORDER BY id DESC",
            asked,
        ):
            found[repo].published.append(Published(*pair))
    rows: list[Any] = []
    # A build between two versions kept one row for each source, in the second one.
    for table, at in (("landed", "at" if _timed(db) else "0"), ("landings", "0")):
        if table in tables:
            # harness: allow-loop-io two fixed schema versions, each a single query for every repository
            rows += db.execute(
                f"SELECT repo,row,{at} FROM {table}"
                " WHERE repo IN (SELECT value FROM json_each(?)) ORDER BY id DESC",
                asked,
            ).fetchall()
    # When an older version wrote its one row is not known. The root says if it counts.
    rows += db.execute(
        "SELECT substr(key,?),value,0 FROM meta"
        " WHERE key IN (SELECT ?||value FROM json_each(?))",
        (len(_LAST) + 1, _LAST, *asked),
    ).fetchall()
    for repo, raw, at in rows:
        records = found[repo]
        try:
            row = replace(
                _landing(json.loads(raw)), at=at if isinstance(at, int) else 0
            )
        except ValueError, TypeError:
            records.damaged = True
            continue
        # This version writes the old row too, once it has applied a landing. An attempt
        # that is not known to have got there says nothing about what an older one did.
        if row.older and any(
            x.applied and (x.source_oid, x.commit) == (row.source_oid, row.commit)
            for x in records.landed
        ):
            continue
        records.begun.append(row)
        if row.applied or row.older:
            records.landed.append(row)
    return found


def _add(db: sqlite3.Connection, repo: str, landing: Landing) -> None:
    db.execute(
        "INSERT OR IGNORE INTO landed(repo,row,at) VALUES(?,?,?)",
        (repo, json.dumps(_facts(landing), sort_keys=True), landing.at),
    )


def remember(
    db: sqlite3.Connection, repo: str, landing: Landing, *, newest: bool = False
) -> None:
    """Write down what a source is about to become, before the root moves, or that it did.

    The same facts again are the same row, with the time of the first. `newest` says that
    the root was moved for it right now: then it is what an older version is told too. What
    such a version wrote itself moves into the table first, and nobody knows its time.
    """
    db.execute(
        "CREATE TABLE IF NOT EXISTS landed(id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " repo TEXT NOT NULL, row TEXT NOT NULL, at INTEGER, UNIQUE(repo, row))"
    )
    if not _timed(db):
        db.execute("ALTER TABLE landed ADD COLUMN at INTEGER")
    landing = replace(landing, at=int(time.time()))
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
        # Keep whole releases. Expiring half of a publication invents a gap.
        "DELETE FROM published WHERE repo=?1 AND (commit_oid,line) NOT IN"
        " (SELECT commit_oid,line FROM published WHERE repo=?1"
        " GROUP BY commit_oid,line ORDER BY max(id) DESC LIMIT ?2)",
        (repo, KEPT),
    )


def surplus(records: Records) -> list[Landing]:
    """The rows before the latest `KEPT`. The caller says which of them can go."""
    return records.begun[KEPT:]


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
