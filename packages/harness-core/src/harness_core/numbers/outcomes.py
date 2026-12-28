"""One result per request, once all its work is accepted and all its revisions were seen live.

Reconcile the whole retained history before picking either week. A second copy can
take back last week's close or release. Nothing here estimates use or impact.
"""

from bisect import bisect_left
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from statistics import median
from sys import float_info
from typing import Any, Final, NamedTuple

from harness_core.numbers import days, result_rows

type Row = dict[str, Any]
type Revision = tuple[str, str]
type Scope = tuple[Revision, frozenset[str]]
_WEEK: Final = 7
_WORK: Final = ("accepted", "open", "unknown", "failed", "reopened", "withdrawn")
_LIVE: Final = ("live", "partial", "unknown", "failed", "back")


def _needed(row: Row, event: Row | None = None) -> set[Scope]:
    """The same commit can carry distinct tickets. Each needs its own complete file list."""
    return {
        ((repo, commit), frozenset(row.get("files", {}).get(repo, ())))
        for repo, commit in (event or row)["revisions"].items()
    }


@dataclass
class _Evidence:
    work: dict[str, list[Row]] = field(default_factory=lambda: defaultdict(list))
    live: dict[Revision, list[Row]] = field(default_factory=lambda: defaultdict(list))
    runs: dict[str, Revision | None] = field(default_factory=dict[str, Revision | None])
    gaps: set[str] = field(default_factory=set[str])
    token_gaps: set[str] = field(default_factory=set[str])
    has_tokens: bool = True
    ways: dict[Revision, list[int]] = field(default_factory=lambda: defaultdict(list))
    refused: dict[Revision, int] = field(default_factory=dict[Revision, int])

    def add(self, part: Row | None, end: int) -> None:
        if part is None:
            self.gaps.add("legacy")
            return
        if not result_rows.valid_part(part):
            self.gaps.add("invalid")
            return
        if not part["complete"]:
            self.gaps.add("incomplete")
        self.has_tokens &= part["tokens"]
        self.token_gaps.update(part["gaps"])
        for row in part.get("ways", []):
            key = row["repo"], row["revision"]
            # Different reports with equal clocks: failure takes precedence.
            if row["at"] < end:
                if row["ok"]:
                    self.ways[key].append(row["at"])
                else:
                    self.refused[key] = max(row["at"], self.refused.get(key, 0))
        for row in part["work"]:
            if row["at"] < end:
                self.work[row["id"]].append(row)
        for row in part["live"]:
            if row["at"] < end:
                revision = row["repo"], row["revision"]
                if self.runs.setdefault(row["id"], revision) != revision:
                    self.runs[row["id"]] = None
                    self.gaps.add("conflict")
                if row["state"] == "live" and not row["seen"]:
                    row = {**row, "state": "unknown"}
                self.live[revision].append(row)

    def _passed(self, revision: Revision, since: int) -> int:
        """Retries alone must not move an earlier acceptance into a later week."""
        dates = self.ways.get(revision, [])
        i = bisect_left(dates, max(since, self.refused.get(revision, 0) + 1))
        return dates[i] if i < len(dates) else 0

    def _checked(self, row: Row) -> Row:
        if history := row.get("reopens"):
            # The earlier proof may itself need ways from a different host.
            events: list[Row] = []
            for event in history:
                if "since" in event:
                    for revision in event["revisions"].items():
                        when = self._passed(revision, event["since"])
                        if not when or when > event["at"]:
                            event = {**event, "revisions": dict[str, str]()}
                            break
                events.append(event)
            row = {**row, "reopens": events}
        if row["reason"] == "handin" and not row.get("files"):
            return {**row, "state": "unknown", "reason": "scope"}
        if row["reason"] not in ("ways", "ways_handin"):
            return row
        at = row["at"]
        for revision in row["revisions"].items():
            when = self._passed(revision, row["since"])
            if not when:
                return {**row, "at": max(at, self.refused.get(revision, 0))}
            at = max(at, when)
        return {
            **row,
            "at": at,
            "state": "accepted",
            "reason": "handin" if row["reason"] == "ways_handin" else "ok",
        }

    def match(self) -> dict[Scope, set[Revision]]:
        """Join scoped checks to the last change of every path at the observed version."""
        paths = defaultdict[Revision, set[frozenset[str]]](set)
        links = defaultdict[Scope, set[Revision]](set)
        for dates in self.ways.values():
            dates.sort()
        for key, rows in self.work.items():
            self.work[key] = [self._checked(row) for row in rows]
            for row in self.work[key]:
                events = list(row.get("reopens", ()))
                if row["state"] == "accepted":
                    events.append(row)
                for event in events:
                    for revision, files in _needed(row, event):
                        paths[revision].add(files)
                        links[revision, files].add(revision)
        for tip, runs in self.live.items():
            for run in runs:
                if not self.runs[run["id"]] or "batch" not in run:
                    continue
                # Each path stands only at its final change in the batch.
                # An earlier committed scope must still match in full and
                # the commit itself must have changed at least one path.
                surviving = set[str]()
                for commit, names in run["batch"]:
                    revision = tip[0], commit
                    changed = set(names)
                    surviving.update(changed)
                    if revision == tip:
                        continue
                    for needed in paths.get(revision, ()):
                        if needed <= surviving and not needed.isdisjoint(changed):
                            links[revision, needed].add(tip)
        return links


class _Release(NamedTuple):
    seen: int
    blocked: str
    at: int
    corrections: set[tuple[str, int]]


def _release(rows: list[Row], boundary: int) -> _Release:
    """A later report of the same sighting cannot undo a rollback. Only a fresh sighting can."""
    bad = [row for row in rows if row["state"] != "live"]
    last = max(bad, key=lambda r: (r["at"], _LIVE.index(r["state"])), default=None)
    at = last["at"] if last else 0
    seen = min(
        (r["seen"] for r in rows if r["state"] == "live" and r["seen"] > at), default=0
    )
    # Keep at most two kinds per week, even if many requests shared many retries.
    corrections = {
        (r["state"], (r["at"] - boundary) // (_WEEK * days.DAY_S))
        for r in bad
        if r["state"] in ("failed", "back") and r["at"] >= boundary
    }
    return _Release(seen, last["state"] if last else "unknown", at, corrections)


@dataclass
class _Week:
    first: int
    cases: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    reasons: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    hours: list[float] = field(default_factory=list[float])
    gaps: set[str] = field(default_factory=set[str])

    def has(self, at: int) -> bool:
        return self.first <= at < self.first + _WEEK * days.DAY_S

    def mark(self, scope: str, state: str, reason: str = "") -> None:
        self.cases[state].add(scope)
        if reason:
            self.reasons[reason].add(scope)

    def report(self, source: _Evidence, project_days: Mapping[str, Row]) -> Row:
        dates = [days.day_of(self.first + i * days.DAY_S) for i in range(_WEEK)]
        tokens = 0
        missing = source.token_gaps.intersection(dates)
        for day in dates:
            if day in project_days:
                row = project_days[day]
                value = row.get("tokens") if type(row) is dict else None
                if (
                    type(value) is int
                    and value >= 0
                    and tokens + value <= float_info.max
                ):
                    tokens += value
                else:
                    missing.add(day)
        # Even a recorded failure shows activity. Silence alone cannot establish
        # that there were zero results.
        gaps = source.gaps | self.gaps
        if not self.cases:
            gaps.add("no_work")
        accepted = len(self.cases["accepted"])
        verified = len(self.cases["verified"])
        delivered = None if gaps else verified
        closed = None if gaps - {"live"} else accepted
        # The denominator does not depend on cost coverage. All turns belong in
        # the numerator, including work on requests which never got a result.
        if not source.has_tokens or missing or not tokens:
            gaps.add("tokens")
        total = (
            None
            if gaps.intersection(
                {"partial", "legacy", "invalid", "incomplete", "conflict", "tokens"}
            )
            else tokens
        )
        return {
            "from": dates[0],
            "until": dates[-1],
            "verified": delivered,
            "accepted": closed,
            "per_day": delivered / _WEEK if delivered is not None else None,
            "median_hours": median(self.hours) if self.hours else None,
            "timed": len(self.hours),
            "tokens": total,
            "tokens_per_verified": total / delivered if total and delivered else None,
            "minimum_tokens_per_verified": tokens / delivered
            if tokens and delivered and gaps == {"tokens"}
            else None,
            "observed_verified": verified,
            "observed_accepted": accepted,
            "observed_tokens": tokens or None,
            "token_gaps": sorted(missing),
            **{
                key: len(self.cases[key])
                for key in (*_WORK[1:], "rolled_back", "unlinked", "via_handin")
            },
            "serious": len(self.cases["serious"]) or None,
            "reasons": {
                key: len(values) for key, values in sorted(self.reasons.items())
            },
            "gaps": sorted(gaps),
        }


def _current(
    rows: list[Row], releases: Mapping[Scope, _Release], weeks: list[_Week]
) -> Row:
    """Resolve copies of one work record. At equal times a correction beats a close."""
    last = max(rows, key=lambda r: (r["at"], _WORK.index(r["state"]), r["reason"]))
    scope = last["scope"]
    # A withdrawn close may also have gone back. Keep both facts even when
    # neither the close nor its delivery can earn credit any more.
    revisions = {
        rev for row in rows if row["state"] == "accepted" for rev in _needed(row)
    }
    for row in rows:
        for event in row.get("reopens", ()):
            revisions.update(_needed(row, event))
            for week in weeks:
                if week.has(event["at"]):
                    week.mark(scope, "reopened", "reopened")
    for revision in revisions:
        if release := releases.get(revision):
            for reason, index in release.corrections:
                state = "rolled_back" if reason == "back" else "failed"
                weeks[index].mark(scope, state, reason)
    for week in weeks:
        for row in rows:
            if week.has(row["at"]):
                if row["serious"]:
                    week.mark(scope, "serious")
                if row["state"] in ("failed", "reopened", "withdrawn"):
                    week.mark(scope, row["state"], row["reason"])
        if week.has(last["at"]) and last["state"] == "unknown":
            week.mark(scope, last["state"], last["reason"])
            week.gaps.add("proof")
    if last["state"] != "accepted":
        return last
    changed = max(
        (
            r["at"]
            for r in rows
            if r["state"] != "accepted" or r["revisions"] != last["revisions"]
        ),
        default=0,
    )
    if changed == last["at"]:
        for week in weeks:
            week.gaps.add("conflict")
        return {**last, "state": "unknown"}
    first = min(r["at"] for r in rows if r["at"] > changed)
    start = min((r["start"] for r in rows if 0 < r["start"] <= first), default=0)
    return {**last, "at": first, "start": start, "again": first if changed else 0}


def _count(
    scope: str,
    rows: list[Row],
    releases: Mapping[Scope, _Release],
    weeks: list[_Week],
) -> None:
    """Every piece is needed. A second copy of a revision adds neither work nor time."""

    # Two work stores can contain the same ticket after a move. Only a
    # plain earlier open with an identical, nonempty contract can be retired.
    def contract(row: Row) -> tuple[str, tuple[tuple[str, tuple[str, ...]], ...]]:
        return row.get("order", ""), tuple(
            sorted((k, tuple(v)) for k, v in row.get("files", {}).items())
        )

    proven = [row for row in rows if row["state"] == "accepted"]
    latest = dict.fromkeys((contract(row) for row in proven), 0)
    for row in proven:
        latest[contract(row)] = max(latest[contract(row)], row["at"])
    outstanding = False
    for row in rows:
        if row["state"] == "accepted":
            continue
        if row["state"] == "open":
            if (
                row.get("files")
                and not row["revisions"]
                and not row["serious"]
                and latest.get(contract(row), 0) > row["at"]
            ):
                continue
            for week in weeks:
                if week.has(row["at"]):
                    week.mark(scope, "open", "open")
        outstanding = True
    if outstanding:
        if proven:
            # Never hide an accepted piece and present a precise denominator
            # when the other record could be a different part of this request.
            dates = {row["at"] for row in rows}
            dates.update(
                releases[key].seen
                for row in proven
                for key in _needed(row)
                if key in releases
            )
            for week in weeks:
                if any(map(week.has, dates)):
                    week.gaps.add("scope")
        return
    rows = proven
    needed = dict[Scope, int]()
    for row in rows:
        for revision in _needed(row):
            needed[revision] = min(needed.get(revision, row["at"]), row["at"])
    # A duplicate that still names the old close cannot backdate a fresh acceptance.
    accepted = max(max(needed.values()), max(row["again"] for row in rows))
    start = min(row["start"] for row in rows)
    delivered = accepted
    missing = False
    for revision in needed:
        release = releases.get(revision)
        if release and release.seen:
            delivered = max(delivered, release.seen)
        else:
            missing = True
            if not release or release.blocked in ("partial", "unknown"):
                at = max(accepted, release.at if release else 0)
                for week in weeks:
                    if week.has(at):
                        week.mark(
                            scope, "unknown", release.blocked if release else "live"
                        )
                    if week.has(accepted) or week.has(at):
                        week.gaps.add("live")
    for week in weeks:
        if week.has(accepted):
            week.mark(scope, "accepted")
        if not missing and week.has(delivered):
            week.mark(scope, "verified")
            if any(row["reason"] == "handin" for row in rows):
                week.mark(scope, "via_handin")
            if start:
                week.hours.append((delivered - start) / 3600)


def compare(
    parts: Sequence[Row | None],
    project_days: Mapping[str, Row],
    until: str,
    *,
    partial: bool = False,
    missing: set[str] | None = None,
    legacy: set[str] | None = None,
) -> Row:
    """Two finished UTC weeks of one project. Costs are for the whole project in each week."""
    end = int(days.begins(until)) + days.DAY_S
    weeks = [_Week(end - i * _WEEK * days.DAY_S) for i in (2, 1)]
    source = _Evidence()
    if partial or not parts:
        source.gaps.add("partial")
    for week in weeks:
        for reason, dates in (("partial", missing), ("legacy", legacy)):
            if dates and any(
                days.day_of(week.first + i * days.DAY_S) in dates for i in range(_WEEK)
            ):
                week.gaps.add(reason)
    for part in parts:
        source.add(part, end)
    links = source.match()
    runs = {
        key: [r for r in rows if source.runs[r["id"]]]
        for key, rows in source.live.items()
    }
    tips = {key: _release(rows, weeks[0].first) for key, rows in runs.items()}
    # A rollback of the observed tip applies even if that report lacks
    # the range. Never chain one inferred match to another.
    releases = {
        key: _release([r for tip in matched for r in runs.get(tip, ())], weeks[0].first)
        for key, matched in links.items()
        if any(tip in runs for tip in matched)
    }
    unlinked = {key for key in tips if tips[key].seen}
    scopes = defaultdict[str, list[Row]](list)
    for rows in source.work.values():
        scope = rows[0]["scope"]
        if any(row["scope"] != scope for row in rows):
            source.gaps.add("conflict")
        else:
            current = _current(rows, releases, weeks)
            scopes[scope].append(current)
            for row in rows:
                for event in row.get("reopens", ()):
                    for key in _needed(row, event):
                        unlinked.difference_update(links[key])
            if current["state"] == "accepted":
                for key in _needed(current):
                    unlinked.difference_update(links[key])
    # A sighting without an accepted match is evidence of a release, but we can't say how
    # many tickets it delivered. Count the revision once, even across machines and retries.
    for revision in unlinked:
        for week in weeks:
            if week.has(tips[revision].seen):
                week.mark(":".join(revision), "unlinked", "unlinked")
                week.gaps.add("unlinked")
    for scope, rows in scopes.items():
        _count(scope, rows, releases, weeks)
    before, now = (week.report(source, project_days) for week in weeks)
    gaps = set(before["gaps"]) | set(now["gaps"])
    return {
        "now": now,
        "before": before,
        "comparable": not gaps,
        "gaps": sorted(gaps),
        "user_accepted": None,
        "impact": None,
    }
