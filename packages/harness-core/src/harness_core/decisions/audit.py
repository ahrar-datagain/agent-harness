"""Read-only, position-ordered inspection. No writer admission or persistent verdicts."""

import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from dataclasses import dataclass, replace
from typing import Any

from harness_core import clock, journal
from harness_core.errors import HarnessError

from . import contract, database, history
from .model import Event, Family, VersionRef, canonical, require
from .storage import ZERO, Compare, Unchanged, safe_dir

PAGE = f"""SELECT {history.DETAILS},
 (SELECT max(child) FROM edge WHERE parent=x.p AND child<=:hi)
 FROM ev x WHERE x.p>:after AND x.p<=:hi ORDER BY x.p"""
# Conditions matter at append time only. Fetch exactly the compared versions
# (the first revision for an absence check) and their ancestors for this page.
COMPARES = f"""WITH RECURSIVE wanted(f,r) AS (
 SELECT value->>0,value->>1 FROM json_each(:checks)),
 walk(p) AS (
 SELECT x.p FROM wanted w CROSS JOIN ev x WHERE x.f=w.f AND x.rev=w.r
 UNION SELECT e.parent FROM walk w CROSS JOIN edge e WHERE e.child=w.p AND e.parent<w.p)
 SELECT {history.DETAILS} FROM walk w CROSS JOIN ev x WHERE x.p=w.p ORDER BY x.p"""
IMPACT = """WITH RECURSIVE impact(root,p) AS (
 SELECT value,value FROM json_each(:roots)
 UNION SELECT i.root,e.child FROM impact i CROSS JOIN edge e
 WHERE e.parent=i.p AND e.child<=:hi)
 SELECT root,count(*)-1 FROM impact GROUP BY root"""


@dataclass(frozen=True)
class Problem:
    position: int
    reason: str
    subject: Family | None = None
    build: str | None = None
    codec: str | None = None
    meaning: int | None = None
    dependents: int = 0


@dataclass(frozen=True)
class Report:
    through: int
    examined: int
    pages: int
    problems: tuple[Problem, ...]


def _pages(
    db: sqlite3.Connection, hi: int, budget: int
) -> Iterator[list[tuple[Any, ...]]]:
    after = 0
    while after < hi:
        page: list[tuple[Any, ...]] = []
        size = 0
        with closing(db.execute(PAGE, {"after": after, "hi": hi})) as rows:
            for data in rows:
                page.append(data)
                row = history.Row(*data[:-4])
                size += len(row.body) + len(row.checks) + len(row.ref)
                # The existing journal budget is a scheduling threshold.
                # A single large event always makes progress in full.
                if size >= budget:
                    break
        require(bool(page), "decision_gap")
        after = page[-1][0]
        yield page


def records(store: contract.Store, page_bytes: int) -> Iterator[history.Row]:
    """Private lossless export in position order through a captured tip.

    No open cursor across yields. A consumer must scan its own presentation
    and discard incomplete output on error.
    """
    require(type(page_bytes) is int and page_bytes > 0)
    if not safe_dir(store.root):
        return
    database.check_files(store.root)
    with database.connection(store.root / "history", write=False) as db:
        hi, tip = database.boundary(db, store.root.name)
        prev = ZERO
        pos = 0
        for page in _pages(db, hi, page_bytes):
            for data in page:
                row = history.Row(*data[:-4])
                require(
                    row.p == pos + 1 and row.prev == prev and row.intact(),
                    "decision_gap",
                )
                row.envelope(store.root.name)
                prev, pos = row.seal, row.p
                yield row
        require((pos, prev) == (hi, tip), "decision_gap")


def _conditions(
    db: sqlite3.Connection, store: contract.Store, page: list[tuple[Any, ...]]
) -> tuple[dict[int, tuple[Compare, ...]], dict[tuple[str, int], history.Fact]]:
    checks: dict[int, tuple[Compare, ...]] = {}
    needed: set[tuple[str, int]] = set()
    for data in page:
        row = history.Row(*data[:-4])
        if row.checks != b"[]":
            items = tuple(
                (Unchanged if "mode" in v else Compare).from_dict(v)
                for v in json.loads(row.checks)
            )
            checks[row.p] = items
            needed.update(
                (history.family_key(c.family), max(1, c.revision)) for c in items
            )
    resolved: dict[tuple[str, int], history.Fact] = {}
    if needed:
        known: dict[int, history.Fact] = {}
        batch = db.execute(COMPARES, {"checks": canonical(sorted(needed))}).fetchall()
        for data in batch:
            fact = history.resolve(store, data, known)
            known[fact.row.p] = fact
            resolved[(fact.row.f, fact.row.rev)] = fact
    return checks, resolved


def _check(
    fact: history.Fact,
    prior: history.Fact | None,
    checks: tuple[Compare, ...],
    compared: dict[tuple[str, int], history.Fact],
    parents: dict[int, history.Fact],
) -> None:
    row, event = fact.row, fact.event
    if event is None:
        return
    require(clock.utc_stamp(clock.parse_utc_stamp(row.at)) == row.at)
    contract.compare_revision(row.rev - 1, prior.row.rev if prior else 0)
    key = contract.receipt_key(event, row.rev - 1)
    require(
        row.idem == key and row.fp == contract.fingerprint(event, key, checks),
        "decision_identity",
    )
    for condition in checks:
        target = compared.get(
            (history.family_key(condition.family), max(1, condition.revision))
        )
        if not condition.revision:
            require(target is None or target.row.p >= row.p, "decision_conflict")
        else:
            require(
                target is not None
                and target.version.ref.family == condition.family
                and target.row.p < row.p
                and (not target.successor or target.successor >= row.p)
                and (
                    isinstance(condition, Unchanged)
                    or (
                        not target.issue
                        and (not target.retired or target.retired >= row.p)
                        and (not target.expires or target.expires > row.at)
                    )
                ),
                "decision_conflict",
            )

    def lookup(v: VersionRef) -> Event:
        parent = parents[v.position].event
        if parent is None:
            raise HarnessError("decision_parent")
        return parent

    contract.check_transition(
        event,
        prior.version if prior else None,
        int(prior.row.seq) if prior else 0,
        bool(prior and prior.row.op == "invalidate"),
        row.at,
        lambda _: None,
        lookup,
    )


def verify(store: contract.Store, page_bytes: int = journal.PAGE_BYTES) -> Report:
    require(type(page_bytes) is int and page_bytes > 0)
    problems: list[Problem] = []
    through = examined = pages = 0
    try:
        if not safe_dir(store.root):
            return Report(0, 0, 0, ())
        database.check_files(store.root)
        with database.connection(store.root / "history", write=False) as db:
            hi, tip = database.boundary(db, store.root.name)
            prev = ZERO
            # Retain only facts with a future consumer or successor. Independent
            # records do not accumulate as the scan progresses.
            parents: dict[int, history.Fact] = {}
            release: dict[int, list[int]] = {}
            previous: dict[int, history.Fact] = {}
            for page in _pages(db, hi, page_bytes):
                pages += 1
                checks, compared = _conditions(db, store, page)
                start = len(problems)
                for data in page:
                    row = history.Row(*data[:-4])
                    pos = row.p
                    require(pos == examined + 1 and row.prev == prev, "decision_gap")
                    fact = history.resolve(store, data[:-1], parents)
                    prior = previous.pop(pos, None)
                    if not fact.issue:
                        try:
                            _check(fact, prior, checks.get(pos, ()), compared, parents)
                        except HarnessError as exc:
                            fact.issue = exc.code
                    if fact.issue:
                        problems.append(
                            Problem(
                                pos,
                                fact.issue,
                                fact.version.ref.family,
                                row.build,
                                row.codec,
                                row.meaning,
                            )
                        )
                    if not problems:
                        through = pos
                    prev, examined = row.seal, pos
                    successor, last = data[-4], data[-1]
                    if successor and successor <= hi:
                        previous[successor] = fact
                    if last:
                        parents[pos] = fact
                        release.setdefault(last, []).append(pos)
                    for old in release.pop(pos, ()):
                        parents.pop(old)
                if start < len(problems):
                    roots = canonical([p.position for p in problems[start:]])
                    counts = dict(db.execute(IMPACT, {"roots": roots, "hi": hi}))
                    for i in range(start, len(problems)):
                        problems[i] = replace(
                            problems[i], dependents=counts[problems[i].position]
                        )
            require(
                (examined, prev) == (hi, tip) and not previous and not parents,
                "decision_gap",
            )
    except (
        sqlite3.Error,
        OSError,
        HarnessError,
        ValueError,
        TypeError,
        KeyError,
        OverflowError,
        RecursionError,
    ):
        problems.append(Problem(examined + 1, "incomplete_history"))
    return Report(through, examined, pages, tuple(problems))
