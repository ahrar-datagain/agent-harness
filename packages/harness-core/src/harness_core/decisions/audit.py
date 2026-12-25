"""Read-only, position-ordered inspection. No writer admission or persistent verdicts."""

import re
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from dataclasses import dataclass, field, replace
from heapq import merge
from itertools import groupby
from typing import Any, Final

from harness_core.errors import HarnessError

from . import contract, database, history, model
from .model import Family, canonical, require
from .storage import ZERO, Compare, Unchanged

PAGE_BYTES: Final = 4 * 1024 * 1024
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
IMPACT = "SELECT child,parent FROM edge WHERE child<=? ORDER BY child DESC"


@dataclass(slots=True)
class _Reach:
    """Distinct descendants in reverse visit order. A whole chain fits one span."""

    spans: list[tuple[int, int]] = field(default_factory=list[tuple[int, int]])
    size: int = 0

    def add(self, start: int, end: int) -> None:
        if self.spans and start <= self.spans[-1][1] + 1:
            lo, hi = self.spans[-1]
            if end > hi:
                self.spans[-1] = (lo, end)
                self.size += end - hi
        else:
            self.spans.append((start, end))
            self.size += end - start + 1

    def include(self, other: _Reach) -> None:
        spans = self.spans
        if spans and spans[-1][1] >= other.spans[0][0]:
            self.spans = []
            self.size = 0
            for start, end in merge(spans, other.spans):
                self.add(start, end)
        else:
            for start, end in other.spans:
                self.add(start, end)


def _counts(db: sqlite3.Connection, hi: int, problems: list[Problem]) -> None:
    """One reverse edge sweep. Union shared paths before counting a problem."""
    by_pos = {issue.position: i for i, issue in enumerate(problems)}
    pending: dict[int, _Reach] = {}

    def report(pos: int, descendants: _Reach) -> None:
        if pos in by_pos:
            i = by_pos[pos]
            problems[i] = replace(problems[i], dependents=descendants.size)

    with closing(db.execute(IMPACT, (hi,))) as rows:
        for rank, (pos, group) in enumerate(groupby(rows, lambda pair: pair[0])):
            reach = pending.pop(pos, _Reach())
            report(pos, reach)
            reach.add(rank, rank)
            parents = {parent for _, parent in group}
            while parents:
                parent = parents.pop()
                if parent in pending:
                    pending[parent].include(reach)
                else:
                    # Move along a single path. Fork only at distinct parents.
                    pending[parent] = (
                        _Reach(reach.spans.copy(), reach.size) if parents else reach
                    )
    for pos, reach in pending.items():
        report(pos, reach)


def _boundary(db: sqlite3.Connection, stream: str) -> tuple[int, str]:
    """Check physical integrity and capture an append-only prefix in the same read."""
    db.execute("BEGIN")
    try:
        hi, tip = database.boundary(db, stream)
        require(
            db.execute("PRAGMA integrity_check").fetchall() == [("ok",)], "decision_gap"
        )
        require(
            db.execute("""SELECT 1 FROM edge e
          LEFT JOIN ev c ON c.p=e.child LEFT JOIN ev p ON p.p=e.parent
          WHERE c.p IS NULL OR p.p IS NULL LIMIT 1""").fetchone()
            is None,
            "decision_gap",
        )
        return hi, tip
    finally:
        db.execute("ROLLBACK")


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
    other_meaning: bool = False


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


def _conditions(
    db: sqlite3.Connection, store: contract.Store, page: list[tuple[Any, ...]]
) -> tuple[dict[int, tuple[Compare, ...]], dict[tuple[str, int], history.Fact]]:
    checks: dict[int, tuple[Compare, ...]] = {}
    needed: set[tuple[str, int]] = set()
    for data in page:
        row = history.Row(*data[:-4])
        if row.checks != b"[]":
            items = row.conditions()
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
) -> None:
    row, event = fact.row, fact.event
    assert event is not None
    contract.compare_revision(row.rev - 1, prior.row.rev if prior else 0)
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
                        # Later corruption is reported at the target. It does
                        # not establish a conflict at the time of this write.
                        (not target.retired or target.retired >= row.p)
                        and (not target.expires or target.expires > row.at)
                    )
                ),
                "decision_conflict",
            )

    contract.check_order(
        event,
        prior.version if prior else None,
        int(prior.row.seq) if prior else 0,
        bool(prior and prior.row.op == "invalidate"),
    )


def verify(store: contract.Store, page_bytes: int = PAGE_BYTES) -> Report:
    require(type(page_bytes) is int and page_bytes > 0)
    problems: list[Problem] = []
    through = examined = pages = 0
    other_meaning = False
    try:
        if not database.ready(store):
            return Report(0, 0, 0, ())
        with database.connection(store.root / "history", write=False) as db:
            hi, tip = _boundary(db, store.root.name)
            prev = ZERO
            # Retain only facts with a future consumer or successor. Independent
            # records do not accumulate as the scan progresses.
            parents: dict[int, history.Fact] = {}
            release: dict[int, list[int]] = {}
            previous: dict[int, history.Fact] = {}
            for page in _pages(db, hi, page_bytes):
                pages += 1
                checks, compared = _conditions(db, store, page)
                for data in page:
                    row = history.Row(*data[:-4])
                    pos = row.p
                    require(pos == examined + 1 and row.prev == prev, "decision_gap")
                    fact = history.resolve(
                        store, data[:-1], parents, checks.get(pos, ())
                    )
                    prior = previous.pop(pos, None)
                    if fact.issue in (None, history.INHERITED):
                        try:
                            _check(fact, prior, checks.get(pos, ()), compared)
                            assert fact.event is not None
                            # An opaque writer may require a stricter decoder than
                            # this reader. Understating a parent's requirement is unsafe.
                            minimum = history.required_profile(
                                fact.event,
                                (
                                    parents[pin.position].row
                                    for pin in fact.event.parents
                                ),
                                store.codec,
                            )
                            require(
                                row.requirement >= minimum, "decision_classification"
                            )
                            original = prior.event if prior else None
                            if not prior or original is not None:
                                require(
                                    contract.classify(
                                        fact.event.body, fact.event.provenance, original
                                    )
                                    == row.tag,
                                    "decision_classification",
                                )
                            require(
                                contract.signal(fact.event.body)
                                == contract.CAUSE[row.tag],
                                "decision_classification",
                            )
                        except HarnessError as exc:
                            fact.issue = exc.code
                    reason = fact.issue
                    other_meaning |= row.meaning != model.MEANING
                    if reason and reason != history.INHERITED:
                        problems.append(
                            Problem(
                                pos,
                                reason,
                                fact.version.ref.family,
                                row.build
                                if re.fullmatch("[0-9a-f]{64}", row.build)
                                else None,
                                row.codec
                                if re.fullmatch(
                                    r"agent-harness/decision/[1-9][0-9]*", row.codec
                                )
                                else None,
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
            require(
                (examined, prev) == (hi, tip) and not previous and not parents,
                "decision_gap",
            )
            if problems:
                _counts(db, hi, problems)
    except HarnessError as exc:
        problems.append(Problem(examined + 1, database.failure(exc)))
    except (
        sqlite3.Error,
        OSError,
        ValueError,
        TypeError,
        KeyError,
        OverflowError,
        RecursionError,
    ):
        problems.append(Problem(examined + 1, "incomplete_history"))
    return Report(through, examined, pages, tuple(problems), other_meaning)
