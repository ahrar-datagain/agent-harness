"""The pure planner: `plan(policy, book, in_use, now)` gives each provider's action, the alerts, and the next wake.

The rules (the accounts design, and the policy schema S14):

- **Room.** An account's room is `(100 − reserve_pct) − used` on its weekly window, and `100 − used` on any other
  general window; the smallest counts. Model-scoped limits are logged, not planned on. A window whose reset time has
  passed counts as reset, even before a fresh reading confirms it (the vendor's reset time is the truth); such a
  choice is marked unconfirmed.
- **Order.** Stay on the account in use while it has room and is inside its `until`; then take the next account after
  it in policy order, wrapping around, that has a usable reading, room, and at least its `min_room_pct`. Never wait on
  one account.
- **Usable reading.** `ok`, or a busy or missing one whose last `ok` is at most 2 checks old. The account in use that
  cannot be read (`in_use_unreadable`) keeps its last known windows, whatever their age: a parked watcher must not go
  blind to the reset it waits for.
- **Broken.** `auth_broken` or `unknown_outcome`, or no reading on two checks in a row (not counting "we did not ask"):
  skipped at once, and alerted. A later `ok` reading clears it.
- **A switch by hand** is only new state: the plan starts from whatever account is in use.
- **Nothing has room.** `park` until the earliest moment an unbroken account regains room, with an alert naming it; or
  `spend_reserves`, which plans again with every reserve at 0 and parks only if still nothing has room.
- **Wake** at the next check, or earlier at the next blocking reset + `wake_after_reset_s`, or at the `until` of the
  account in use.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import IntEnum

from harness_host.accounts.policy import AccountPolicy, Policy, ProviderPolicy
from harness_host.accounts.readings import Reading, ReadingBook, Status, Window

STALE_CHECKS = 2
# A check may start up to its 60 s budget late, so "2 checks old" allows that much more.
CHECK_BUDGET_S = 60
OUTSIDE = "(outside the policy)"
RESET_SAME_S = (
    120.0  # two readings of one window report its reset within this of each other
)


@dataclass(frozen=True, slots=True)
class InUse:
    """The account in use, as a policy label (OUTSIDE for one the policy does not list; None: no sign-in)."""

    account: str | None
    certain: bool
    source: str
    cause: str | None = None


@dataclass(frozen=True, slots=True)
class View:
    provider: str
    account: str
    order: int | None
    status: str | None
    reading_age_s: float | None
    usable: bool
    room_pct: float | None
    room_no_reserve: float | None
    blocked_until: float | None
    blocked_until_no_reserve: float | None
    reset_passed: bool
    room_before_reset: float | None
    room_before_reset_no_reserve: float | None
    broken: str | None
    skip: str | None
    until_at: float | None
    weekly_rate: float | None
    five_hour_rate: float | None

    def to_json(self) -> dict[str, object]:
        return {
            "account": self.account,
            "status": self.status,
            "age_s": None if self.reading_age_s is None else round(self.reading_age_s),
            "usable": self.usable,
            "room_pct": _r(self.room_pct),
            "room_no_reserve": _r(self.room_no_reserve),
            "blocked_until": self.blocked_until,
            "reset_passed": self.reset_passed,
            "broken": self.broken,
            "skip": self.skip,
            "until_at": self.until_at,
            "weekly_rate_pct_h": _r(self.weekly_rate),
            "five_hour_rate_pct_h": _r(self.five_hour_rate),
        }


@dataclass(frozen=True, slots=True)
class Decision:
    """action: stay | switch | park | resume | alert | report."""

    provider: str
    action: str
    account: str | None
    from_account: str | None
    reason: str
    park_until: float | None = None
    confirmed: bool = True
    room_pct: float | None = None
    # What the room was judged on: "reading" (the reading as read) or "reset_passed_by_clock" (a reset time that has
    # passed since the reading, not yet confirmed by a new one).
    basis: str = "reading"

    def to_json(self) -> dict[str, object]:
        return {
            "provider": self.provider,
            "action": self.action,
            "account": self.account,
            "from": self.from_account,
            "reason": self.reason,
            "park_until": self.park_until,
            "confirmed": self.confirmed,
            "basis": self.basis,
            "room_pct": _r(self.room_pct),
        }


@dataclass(frozen=True, slots=True)
class Alert:
    provider: str
    account: str | None
    cause: str
    earliest_reset: float | None = None

    @property
    def key(self) -> str:
        return f"{self.provider}/{self.account or ''}/{self.cause}"

    def to_json(self) -> dict[str, object]:
        return {
            "provider": self.provider,
            "account": self.account,
            "cause": self.cause,
            "earliest_reset": self.earliest_reset,
        }


@dataclass(frozen=True, slots=True)
class Plan:
    decisions: tuple[Decision, ...]
    alerts: tuple[Alert, ...]
    views: tuple[View, ...]
    next_wake: float
    next_event: float | None
    wake_reason: str

    def decision(self, provider: str) -> Decision | None:
        for d in self.decisions:
            if d.provider == provider:
                return d
        return None


def _r(value: float | None) -> float | None:
    return None if value is None else round(value, 2)


def allowance_s(policy: Policy) -> float:
    return STALE_CHECKS * policy.check_s + CHECK_BUDGET_S


def usable_reading(
    book: ReadingBook, provider: str, account: str, now: float, allowance: float
) -> Reading | None:
    latest = book.latest(provider, account)
    if latest is None:
        return None
    if latest.status is Status.OK and now - latest.observed_at <= allowance:
        return latest
    last = book.last_ok_of(provider, account)
    if latest.status is Status.IN_USE_UNREADABLE:
        return last
    if (
        latest.status in (Status.OK, Status.RATE_LIMITED, Status.NO_READING)
        and last is not None
    ):
        if now - last.observed_at <= allowance:
            return last
    return None


def broken_cause(series: Sequence[Reading]) -> str | None:
    """Broken: the newest reading that was asked says so, or two asked readings in a row gave nothing."""
    asked = [
        r
        for r in reversed(series)
        if not (r.status is Status.NO_READING and not r.counts_as_failure)
    ]
    if not asked:
        return None
    if asked[0].status is Status.AUTH_BROKEN:
        return "auth_broken"
    if asked[0].status is Status.UNKNOWN_OUTCOME:
        return "unknown_outcome"
    if len(asked) >= 2 and asked[0].counts_as_failure and asked[1].counts_as_failure:
        return "no_reading_twice"
    return None


def next_qualifying_reset(
    windows: Sequence[Window],
    blocked: bool,
    reserve: float,
    now: float,
    minimum: float,
    until_at: float | None,
) -> float | None:
    """All insufficient windows must reset. A standalone block clears on any general reset."""
    first = last = None
    for w in windows:
        if w.scope is not None:
            continue
        limit = 100.0 - reserve if w.kind == "weekly" else 100.0
        if limit <= 0 or limit < minimum:
            return None
        reset = w.resets_at
        if reset is not None:
            if reset <= now:
                blocked = False
                continue
            first = reset if first is None else min(first, reset)
        remaining = limit - w.used_pct
        if remaining <= 0 or remaining < minimum:
            if reset is None:
                return None
            last = reset if last is None else max(last, reset)
    wake = last if last is not None else first if blocked else None
    if wake is not None and until_at is not None and wake >= until_at:
        return None
    return wake


def room(
    windows: Sequence[Window],
    blocked: bool,
    reserve: float,
    now: float,
    *,
    minimum: float = 0,
    until_at: float | None = None,
) -> tuple[float, float, float | None, float | None, bool, float, float]:
    """(room at reserve, room at no reserve, regains room at reserve, at no reserve, a reset passed, and the room as
    read, before any passed reset, at reserve and at no reserve)."""
    heads: list[float] = []
    heads0: list[float] = []
    heads_read: list[float] = []
    heads_read0: list[float] = []
    reset_passed = False
    for w in windows:
        if w.scope is not None:
            continue
        used = w.used_pct
        passed = w.resets_at is not None and w.resets_at <= now
        limit = 100.0 - reserve if w.kind == "weekly" else 100.0
        heads_read.append(limit - used)
        heads_read0.append(100.0 - used)
        if passed:
            used = 0.0
            reset_passed = True
        h, h0 = limit - used, 100.0 - used
        heads.append(h)
        heads0.append(h0)
    r = min(heads) if heads else 100.0 - reserve
    r0 = min(heads0) if heads0 else 100.0
    read = min(heads_read) if heads_read else r
    read0 = min(heads_read0) if heads_read0 else r0
    if blocked:
        read, read0 = min(read, 0.0), min(read0, 0.0)
        if not reset_passed:
            r, r0 = min(r, 0.0), min(r0, 0.0)

    def wake(remaining: float, keep: float) -> float | None:
        if remaining > 0 and remaining >= minimum:
            return None
        return next_qualifying_reset(windows, blocked, keep, now, minimum, until_at)

    return r, r0, wake(r, reserve), wake(r0, 0), reset_passed, read, read0


def rate(series: Sequence[Reading], kind: str) -> float | None:
    """% per hour on one general window, from the newest run of `ok` readings inside the same window."""
    points: list[tuple[float, float, float | None]] = []
    for r in series:
        if r.status is not Status.OK:
            continue
        for w in r.windows:
            if w.scope is None and w.kind == kind:
                points.append((r.observed_at, w.used_pct, w.resets_at))
                break
    segment: list[tuple[float, float, float | None]] = []
    for p in reversed(points):
        if segment:
            a, b = p[2], segment[-1][2]
            if (a is None) != (b is None) or (
                a is not None and b is not None and abs(a - b) > RESET_SAME_S
            ):
                break
        segment.append(p)
    if len(segment) < 2:
        return None
    newest, oldest = segment[0], segment[-1]
    span = newest[0] - oldest[0]
    if span < 60:
        return None
    return max(0.0, (newest[1] - oldest[1]) / span * 3600)


def view(
    provider: str,
    account: AccountPolicy,
    order: int | None,
    book: ReadingBook,
    now: float,
    allowance: float,
    *,
    current: bool = True,
) -> View:
    series = book.series(provider, account.account)
    latest = series[-1] if series else None
    reading = usable_reading(book, provider, account.account, now, allowance)
    broken = broken_cause(series)
    skip = None
    if (
        latest is not None
        and latest.status is Status.NO_READING
        and latest.cause == "unknown_to_tools"
    ):
        skip = "unknown_to_tools"
    elif account.until_at is not None and now >= account.until_at:
        skip = "until_passed"
    elif reading is None:
        skip = "no_usable_reading"
    r = r0 = bu = bu0 = None
    passed = False
    before = before0 = None
    if reading is not None:
        r, r0, bu, bu0, passed, before, before0 = room(
            reading.windows,
            reading.blocked,
            account.reserve_pct,
            now,
            minimum=0 if current else account.min_room_pct,
            until_at=account.until_at,
        )
    return View(
        provider,
        account.account,
        order,
        None if latest is None else latest.status.value,
        None if reading is None else max(0.0, now - reading.observed_at),
        reading is not None,
        r,
        r0,
        bu,
        bu0,
        passed,
        before,
        before0,
        broken,
        skip,
        account.until_at,
        rate(series, "weekly"),
        rate(series, "five_hour"),
    )


def _qualifies(
    v: View, account: AccountPolicy, *, no_reserve: bool, as_read: bool = False
) -> bool:
    """A switch target. `as_read`: judged on its reading as read, before any reset that has passed only by the
    clock (a confirmed candidate)."""
    if as_read:
        room_pct = v.room_before_reset_no_reserve if no_reserve else v.room_before_reset
    else:
        room_pct = v.room_no_reserve if no_reserve else v.room_pct
    return (
        v.broken is None
        and v.skip is None
        and room_pct is not None
        and room_pct > 0
        and room_pct >= account.min_room_pct
    )


def _keeps(v: View, *, no_reserve: bool) -> bool:
    room_pct = v.room_no_reserve if no_reserve else v.room_pct
    return v.broken is None and v.skip is None and room_pct is not None and room_pct > 0


class Rank(IntEnum):
    """Lower is better. Policy rotation breaks ties within a rank."""

    READING = 0
    RESET = 1
    RESERVE = 2
    RESERVE_RESET = 3
    SKIP = 4


def candidate_rank(v: View, account: AccountPolicy, spend: bool) -> Rank:
    if _qualifies(v, account, no_reserve=False):
        return (
            Rank.READING
            if _qualifies(v, account, no_reserve=False, as_read=True)
            else Rank.RESET
        )
    if spend and _qualifies(v, account, no_reserve=True):
        return (
            Rank.RESERVE
            if _qualifies(v, account, no_reserve=True, as_read=True)
            else Rank.RESERVE_RESET
        )
    return Rank.SKIP


def decide(
    p: ProviderPolicy,
    cur_view: View | None,
    candidate: View | None,
    rank: Rank,
    earliest: float | None,
) -> Decision:
    """One selection rule for a live check and for every projected event."""
    current = cur_view.account if cur_view is not None else None
    spend = p.when_none_has_room == "spend_reserves"
    if (
        cur_view is not None
        and cur_view.broken is None
        and cur_view.skip == "no_usable_reading"
    ):
        return Decision(p.name, "stay", current, None, "in_use_no_reading")
    if cur_view is not None:
        normal = _keeps(cur_view, no_reserve=False)
        if normal or (
            spend and rank >= Rank.RESERVE and _keeps(cur_view, no_reserve=True)
        ):
            before = (
                cur_view.room_before_reset
                if normal
                else cur_view.room_before_reset_no_reserve
            )
            remaining = cur_view.room_pct if normal else cur_view.room_no_reserve
            if cur_view.reset_passed and before is not None and before <= 0:
                return Decision(
                    p.name,
                    "resume",
                    current,
                    None,
                    "reset_passed",
                    confirmed=False,
                    room_pct=remaining,
                    basis="reset_passed_by_clock",
                )
            return Decision(
                p.name,
                "stay",
                current,
                None,
                "in_use_has_room" if normal else "spending_reserves",
                room_pct=remaining,
            )

    if cur_view is None:
        why = "no_sign_in"
    elif cur_view.broken is not None:
        why = "in_use_broken"
    elif cur_view.skip == "until_passed":
        why = "in_use_until_passed"
    else:
        why = "in_use_full"

    if candidate is None:
        return Decision(p.name, "park", current, None, why, park_until=earliest)
    reserve = rank >= Rank.RESERVE
    confirmed = rank in (Rank.READING, Rank.RESERVE)
    return Decision(
        p.name,
        "switch",
        candidate.account,
        current,
        "spending_reserves" if reserve else why,
        confirmed=confirmed,
        room_pct=candidate.room_no_reserve if reserve else candidate.room_pct,
        basis="reading" if confirmed else "reset_passed_by_clock",
    )


def plan_provider(
    policy: Policy,
    p: ProviderPolicy,
    book: ReadingBook,
    in_use: InUse | None,
    now: float,
) -> tuple[Decision, list[Alert], list[View], list[tuple[float, str]]]:
    allowance = allowance_s(policy)
    iu = in_use or InUse(None, False, "none", "no_in_use_source")
    views = [
        view(p.name, a, i, book, now, allowance, current=a.account == iu.account)
        for i, a in enumerate(p.accounts)
    ]
    alerts: list[Alert] = []
    events: list[tuple[float, str]] = []
    for v in views:
        latest = book.latest(p.name, v.account)
        if v.broken is not None:
            alerts.append(Alert(p.name, v.account, v.broken))
        elif v.skip == "unknown_to_tools":
            alerts.append(Alert(p.name, v.account, "unknown_to_tools"))
        elif (
            latest is not None
            and latest.status is Status.NO_READING
            and latest.cause == "no_source"
        ):
            alerts.append(Alert(p.name, v.account, "no_source"))
    if p.mode == "report":
        return (
            Decision(p.name, "report", iu.account, None, "report_only"),
            alerts,
            views,
            events,
        )
    if not iu.certain:
        alerts.append(Alert(p.name, None, "in_use_uncertain"))
        return (
            Decision(p.name, "alert", None, None, "in_use_uncertain"),
            alerts,
            views,
            events,
        )

    current = iu.account
    cur_policy: AccountPolicy | None = None
    cur_view: View | None = None
    if current is not None:
        cur_policy = p.get(current)
        if cur_policy is None:
            cur_policy = AccountPolicy(current)
            alerts.append(Alert(p.name, None, "in_use_not_in_policy"))
            cur_view = view(p.name, cur_policy, None, book, now, allowance)
            views.append(cur_view)
        else:
            cur_view = views[p.index_of(current) or 0]

    unbroken = [
        v for v in views if v.broken is None and v.skip in (None, "no_usable_reading")
    ]
    for v in unbroken:
        for t in (
            v.blocked_until,
            v.blocked_until_no_reserve
            if p.when_none_has_room == "spend_reserves"
            else None,
        ):
            if t is not None and t > now:
                events.append((t + policy.wake_after_reset_s, "reset"))
    if (
        cur_view is not None
        and cur_view.until_at is not None
        and cur_view.until_at > now
    ):
        events.append((cur_view.until_at, "until"))

    spend = p.when_none_has_room == "spend_reserves"
    earliest = min(
        (
            t
            for v in unbroken
            if (t := (v.blocked_until_no_reserve if spend else v.blocked_until))
            is not None
            and t > now
        ),
        default=None,
    )
    candidate = None
    rank = Rank.SKIP
    start = (
        cur_view.order + 1 if cur_view is not None and cur_view.order is not None else 0
    )
    for offset in range(len(p.accounts)):
        i = (start + offset) % len(p.accounts)
        if views[i] is cur_view:
            continue
        priority = candidate_rank(views[i], p.accounts[i], spend)
        if priority < rank:
            candidate, rank = views[i], priority
            if rank == Rank.READING:
                break
    decision = decide(p, cur_view, candidate, rank, earliest)
    if decision.action == "park":
        alerts.append(Alert(p.name, None, "none_has_room", earliest))
    elif decision.reason == "in_use_no_reading":
        alerts.append(Alert(p.name, current, "in_use_no_reading"))
    return decision, alerts, views, events


def plan(
    policy: Policy, book: ReadingBook, in_use: Mapping[str, InUse], now: float
) -> Plan:
    decisions: list[Decision] = []
    alerts: list[Alert] = []
    views: list[View] = []
    events: list[tuple[float, str]] = []
    for p in policy.providers:
        d, a, v, e = plan_provider(policy, p, book, in_use.get(p.name), now)
        decisions.append(d)
        alerts.extend(a)
        views.extend(v)
        events.extend(e)
    future = [e for e in events if e[0] > now]
    next_event = min(future) if future else None
    tick = now + policy.check_s
    if next_event is not None and next_event[0] < tick:
        return Plan(
            tuple(decisions),
            tuple(alerts),
            tuple(views),
            next_event[0],
            next_event[0],
            next_event[1],
        )
    return Plan(
        tuple(decisions),
        tuple(alerts),
        tuple(views),
        tick,
        None if next_event is None else next_event[0],
        "check",
    )


# ---- after a switch (an output only here; the switching runner sends them) ----

CONTINUE = "Continue where you left off."


@dataclass(frozen=True, slots=True)
class ThreadState:
    thread_id: str
    parent_thread_id: (
        str | None
    )  # the nearest parent in its lineage; None for a top-level thread
    newest_run_id: str | None
    newest_run_failed_on_limit: bool
    stopped_at: float | None = None


@dataclass(frozen=True, slots=True)
class Nudge:
    thread_id: str
    run_id: str
    text: str = CONTINUE


@dataclass(frozen=True, slots=True)
class ParentReport:
    parent_thread_id: str
    child_thread_id: str
    stopped_at: float | None
    account: str


def after_switch(
    threads: Sequence[ThreadState],
    *,
    to_account: str,
    already: frozenset[tuple[str, str]] = frozenset(),
) -> tuple[Nudge | ParentReport, ...]:
    """Nudge each top-level thread whose newest run stopped on its usage limit, once per (thread, run); report each
    such delegated child to its parent instead, never nudging it: the parent owns its children."""
    out: list[Nudge | ParentReport] = []
    for t in threads:
        if not t.newest_run_failed_on_limit or t.newest_run_id is None:
            continue
        if t.parent_thread_id is not None:
            out.append(
                ParentReport(t.parent_thread_id, t.thread_id, t.stopped_at, to_account)
            )
        elif (t.thread_id, t.newest_run_id) not in already:
            out.append(Nudge(t.thread_id, t.newest_run_id))
    return tuple(out)
