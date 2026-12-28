"""One result per request, once all its work is accepted and all its revisions were seen live.

Reconcile the whole retained history before picking either week. A second copy can
take back last week's close or release. Nothing here estimates use or impact.
"""

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from statistics import median
from sys import float_info
from typing import Any, Final, NamedTuple

from harness_core.numbers import days, result_rows

type Row = dict[str, Any]
type Revision = tuple[str, str]
_WEEK: Final = 7
_WORK: Final = ("accepted", "open", "unknown", "failed", "reopened", "withdrawn")
_LIVE: Final = ("live", "partial", "unknown", "failed", "back")


@dataclass
class _Evidence:
    work: dict[str, list[Row]] = field(default_factory=lambda: defaultdict(list))
    live: dict[Revision, list[Row]] = field(default_factory=lambda: defaultdict(list))
    runs: dict[str, Revision | None] = field(default_factory=dict[str, Revision | None])
    gaps: set[str] = field(default_factory=set[str])
    token_gaps: set[str] = field(default_factory=set[str])
    has_tokens: bool = True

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
        total = None if source.gaps or "tokens" in gaps else tokens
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
    rows: list[Row], releases: Mapping[Revision, _Release], weeks: list[_Week]
) -> Row:
    """Resolve copies of one work record. At equal times a correction beats a close."""
    last = max(rows, key=lambda r: (r["at"], _WORK.index(r["state"]), r["reason"]))
    scope = last["scope"]
    # A withdrawn close may also have gone back. Keep both facts even when
    # neither the close nor its delivery can earn credit any more.
    revisions = {
        rev
        for row in rows
        if row["state"] == "accepted"
        for rev in row["revisions"].items()
    }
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
        if week.has(last["at"]) and last["state"] in ("unknown", "open"):
            week.mark(scope, last["state"], last["reason"])
            if last["state"] == "unknown":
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
    releases: Mapping[Revision, _Release],
    weeks: list[_Week],
) -> None:
    """Every piece is needed. A second copy of a revision adds neither work nor time."""
    if any(row["state"] != "accepted" for row in rows):
        return
    needed = dict[Revision, int]()
    for row in rows:
        for revision in row["revisions"].items():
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
) -> Row:
    """Two finished UTC weeks of one project. Costs are for the whole project in each week."""
    end = int(days.begins(until)) + days.DAY_S
    weeks = [_Week(end - i * _WEEK * days.DAY_S) for i in (2, 1)]
    source = _Evidence()
    if partial or not parts:
        source.gaps.add("partial")
    for part in parts:
        source.add(part, end)
    releases = {
        key: _release([r for r in rows if source.runs[r["id"]]], weeks[0].first)
        for key, rows in source.live.items()
    }
    unlinked = {key for key, release in releases.items() if release.seen}
    scopes = defaultdict[str, list[Row]](list)
    for rows in source.work.values():
        scope = rows[0]["scope"]
        if any(row["scope"] != scope for row in rows):
            source.gaps.add("conflict")
        else:
            current = _current(rows, releases, weeks)
            scopes[scope].append(current)
            if current["state"] == "accepted":
                unlinked.difference_update(current["revisions"].items())
    # A sighting without an accepted match is evidence of a release, but we can't say how
    # many tickets it delivered. Count the revision once, even across machines and retries.
    for revision in unlinked:
        for week in weeks:
            if week.has(releases[revision].seen):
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
