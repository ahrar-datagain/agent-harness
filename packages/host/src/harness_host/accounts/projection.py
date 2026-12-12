"""The 24-hour projection: use the planner's selection rule at each change of account or capacity.

Events are: the account in use reaching a limit at its measured rate, a window resetting, an `until` passing. The
account in use spends at the workload's measured rate (the % per hour of whichever account was in use); every other
account keeps its own measured drift (use on other machines). It assumes the same % per hour on every account, which
plans of different sizes do not have: it is labelled a projection, never a promise.
"""

import datetime as dt
import math
from collections.abc import Mapping
from dataclasses import dataclass, replace

from harness_host.accounts.planner import (
    InUse,
    Rank,
    View,
    allowance_s,
    candidate_rank,
    decide,
    next_qualifying_reset,
    room,
    usable_reading,
    view,
)
from harness_host.accounts.policy import AccountPolicy, Policy, ProviderPolicy
from harness_host.accounts.readings import ReadingBook, Window

LABEL = (
    "projection (assumes the same % per hour on every account; plans differ in size)"
)
WEEK_S = 7 * 86400
FIVE_HOURS_S = 5 * 3600


@dataclass(frozen=True, slots=True)
class Step:
    at: float
    provider: str
    action: str
    account: str | None
    from_account: str | None
    reason: str
    park_until: float | None = None

    def to_json(self) -> dict[str, object]:
        return {
            "at": self.at,
            "provider": self.provider,
            "action": self.action,
            "account": self.account,
            "from": self.from_account,
            "reason": self.reason,
            "park_until": self.park_until,
        }


@dataclass(slots=True)
class _Account:
    """One lazy window snapshot. Between resets, idle drift can only remove room."""

    policy: AccountPolicy
    state: View
    windows: tuple[Window, ...]
    blocked: bool
    at: float

    def rates(self) -> dict[str, float]:
        return {
            "weekly": self.state.weekly_rate or 0,
            "five_hour": self.state.five_hour_rate or 0,
        }

    def advance(self, now: float, rates: Mapping[str, float], *, active: bool) -> None:
        if now <= self.at:
            return
        v = self.state
        if v.until_at is not None and now >= v.until_at:
            self.state = replace(v, skip="until_passed")
            self.at = now
            return
        if not v.usable:
            self.at = now
            return
        updated: list[Window] = []
        passed = v.reset_passed
        peak_room = v.room_before_reset
        peak_room0 = v.room_before_reset_no_reserve
        assert peak_room is not None and peak_room0 is not None
        for w in self.windows:
            start, used, reset = self.at, w.used_pct, w.resets_at
            rate = rates.get(w.kind, 0)
            if reset is not None and reset <= now:
                passed = True
                self.blocked = False
                period = (
                    WEEK_S
                    if w.kind == "weekly"
                    else FIVE_HOURS_S
                    if active and w.kind == "five_hour"
                    else None
                )
                # Integrate right up to the reset even if no earlier event
                # inspected this account. A complete intervening period may
                # also have filled before the last reset.
                peak = used + rate * max(0, reset - start) / 3600
                if period is not None:
                    if now - reset >= period:
                        peak = max(peak, rate * period / 3600)
                    reset += ((now - reset) // period) * period
                headroom = 100.0 - min(100.0, peak)
                reserve = self.policy.reserve_pct if w.kind == "weekly" else 0
                peak_room = min(peak_room, headroom - reserve)
                peak_room0 = min(peak_room0, headroom)
                used = 0.0
                start = max(start, reset)
                reset = reset + period if period is not None else None
            used = min(100.0, used + rate * (now - start) / 3600)
            updated.append(Window(w.kind, used, reset))
        self.at = now
        self.windows = tuple(updated)
        r, r0, bu, bu0, _, before, before0 = room(
            updated, self.blocked, self.policy.reserve_pct, now, until_at=v.until_at
        )
        # A simulated reset is not a new reading. It cannot promote an
        # unconfirmed switch target above one that already had room.
        if passed:
            before = min(before, peak_room)
            before0 = min(before0, peak_room0)
        self.state = replace(
            v,
            room_pct=r,
            room_no_reserve=r0,
            blocked_until=bu,
            blocked_until_no_reserve=bu0,
            reset_passed=passed,
            room_before_reset=before,
            room_before_reset_no_reserve=before0,
        )

    def next_reset(self) -> float:
        return min(
            (
                w.resets_at
                for w in self.windows
                if w.resets_at is not None and w.resets_at > self.at
            ),
            default=math.inf,
        )

    def next_fill(self, workload: Mapping[str, float], spending: bool) -> float:
        at = math.inf
        for w in self.windows:
            rate = workload.get(w.kind, 0)
            if rate <= 0:
                continue
            limit = 100.0
            if w.kind == "weekly" and not spending:
                limit -= self.policy.reserve_pct
            used = (
                0 if w.resets_at is not None and w.resets_at <= self.at else w.used_pct
            )
            if used < limit:
                # A sub-ulp interval still has to advance the simulation clock.
                at = min(
                    at,
                    max(
                        math.nextafter(self.at, math.inf),
                        self.at + (limit - used) * 3600 / rate,
                    ),
                )
        return at


class _Rotation:
    """Index idle accounts in policy order. A segment tree stores the best rank
    and earliest possible improvement in each range. One switch or reset updates
    one path to the root, without a full scan even on consecutive switches.
    """

    def __init__(self, accounts: list[_Account], spend: bool, current: _Account | None):
        self.accounts = accounts
        self.spend = spend
        self.base = 1 << (max(1, len(accounts)) - 1).bit_length()
        self.ranks = [(Rank.SKIP, -1)] * (2 * self.base)
        self.resets = [(math.inf, -1)] * (2 * self.base)
        for i, a in enumerate(accounts):
            if a is not current:
                self._leaf(i)
        for node in range(self.base - 1, 0, -1):
            self._combine(node)

    def _leaf(self, i: int) -> None:
        a = self.accounts[i]
        v = a.state
        rank = candidate_rank(v, a.policy, self.spend)
        self.ranks[self.base + i] = (rank, i)
        reset = math.inf
        if v.broken is None and v.skip is None and rank >= Rank.RESERVE:
            # Even a reserve candidate can regain ordinary room while we spend.
            fallback = self.spend and rank == Rank.SKIP
            wake = next_qualifying_reset(
                a.windows,
                a.blocked,
                0 if fallback else a.policy.reserve_pct,
                a.at,
                a.policy.min_room_pct,
                v.until_at,
            )
            if wake is not None:
                reset = wake
        self.resets[self.base + i] = (reset, i)

    def _combine(self, node: int) -> None:
        left = node * 2
        self.ranks[node] = min(self.ranks[left], self.ranks[left + 1])
        self.resets[node] = min(self.resets[left], self.resets[left + 1])

    def update(self, i: int, *, active: bool = False) -> None:
        node = self.base + i
        if active:
            self.ranks[node] = (Rank.SKIP, i)
            self.resets[node] = (math.inf, i)
        else:
            self._leaf(i)
        while node > 1:
            node //= 2
            self._combine(node)

    def _next(self, after: int) -> tuple[Rank, int]:
        best = self.ranks[1]
        if best[1] > after or best[0] == Rank.SKIP:
            return best
        # Find the first equal-rank candidate after the cursor, wrapping to
        # the root's first candidate only when the suffix has none.
        node = self.base + after
        while node > 1:
            if node % 2 == 0 and self.ranks[node + 1][0] == best[0]:
                return self.ranks[node + 1]
            node //= 2
        return best

    def earliest(self, now: float) -> float:
        # Drift can delay a previously qualifying reset, even indefinitely.
        # Verify just the earliest entry until the minimum is current.
        while True:
            reset, i = self.resets[1]
            if reset == math.inf or self.accounts[i].at == now:
                return reset
            a = self.accounts[i]
            a.advance(now, a.rates(), active=False)
            self.update(i)

    def pick(self, now: float, after: int) -> tuple[Rank, _Account | None]:
        while self.resets[1][0] <= now:
            i = self.resets[1][1]
            a = self.accounts[i]
            a.advance(now, a.rates(), active=False)
            self.update(i)
        while True:
            rank, i = self._next(after)
            if rank == Rank.SKIP:
                return rank, None
            a = self.accounts[i]
            if a.at == now:
                return rank, a
            # Only recheck the selected account for drift or expiry. A stale
            # rank can be too optimistic, never too pessimistic after resets.
            a.advance(now, a.rates(), active=False)
            self.update(i)


def _project_provider(
    p: ProviderPolicy,
    book: ReadingBook,
    iu: InUse,
    now: float,
    end: float,
    allowance: float,
) -> list[Step]:
    def snapshot(a: AccountPolicy, i: int | None) -> _Account:
        v = view(p.name, a, i, book, now, allowance)
        reading = usable_reading(book, p.name, a.account, now, allowance)
        windows = (
            tuple(w for w in reading.windows if w.scope is None) if reading else ()
        )
        return _Account(a, v, windows, bool(reading and reading.blocked), now)

    accounts = [snapshot(a, i) for i, a in enumerate(p.accounts)]
    current = next((a for a in accounts if a.policy.account == iu.account), None)
    if current is None and iu.account is not None:
        current = snapshot(AccountPolicy(iu.account), None)
    workload = current.rates() if current else {}
    spend = p.when_none_has_room == "spend_reserves"
    idle = _Rotation(accounts, spend, current)
    steps: list[Step] = []
    parked = False
    t = now
    while t < end:
        if current:
            current.advance(t, {} if parked else workload, active=not parked)
        v = current.state if current else None
        order = v.order if v else None
        rank, target = idle.pick(t, order if order is not None else -1)
        earliest = idle.earliest(t) if target is None else math.inf
        if current and v and v.skip is None and v.broken is None:
            blocked = v.blocked_until_no_reserve if spend else v.blocked_until
            if blocked is not None:
                earliest = min(earliest, blocked)
        d = decide(
            p,
            v,
            target.state if target else None,
            rank,
            earliest if earliest < math.inf else None,
        )
        if d.action == "switch":
            assert target is not None and target.state.order is not None
            steps.append(Step(t, p.name, "switch", d.account, d.from_account, d.reason))
            if order is not None:
                idle.update(order)
            current = target
            idle.update(target.state.order, active=True)
            parked = False
            continue
        if d.action == "park":
            if not parked:
                steps.append(
                    Step(t, p.name, "park", d.account, None, d.reason, d.park_until)
                )
            parked = True
            t = earliest
            continue
        if parked or (d.action == "resume" and t == now and not steps):
            steps.append(Step(t, p.name, "resume", d.account, None, d.reason))
        parked = False
        assert current is not None and v is not None
        spending = v.room_pct is not None and v.room_pct <= 0
        t = min(
            current.next_fill(workload, spending),
            current.next_reset(),
            v.until_at if v.until_at is not None else math.inf,
            idle.resets[1][0] if spending else math.inf,
        )
    return steps


def project(
    policy: Policy,
    book: ReadingBook,
    in_use: Mapping[str, InUse],
    now: float,
    hours: float = 24.0,
) -> tuple[list[Step], bool]:
    """Project to a finite horizon. Each iteration advances time or adopts a qualified target."""
    end = now + hours * 3600
    if not math.isfinite(end) or hours <= 0:
        raise ValueError("projection requires a finite positive duration")
    steps: list[Step] = []
    for p in policy.providers:
        iu = in_use.get(p.name)
        if p.mode != "report" and iu is not None and iu.certain:
            steps.extend(_project_provider(p, book, iu, now, end, allowance_s(policy)))
    steps.sort(key=lambda s: s.at)
    return steps, True


def render(steps: list[Step], complete: bool, tz: dt.tzinfo) -> str:
    lines = [LABEL + ":"]
    if not steps:
        lines.append("  no switch or park expected in this window")
    for s in steps:
        when = dt.datetime.fromtimestamp(s.at, tz).strftime("%a %d %b %H:%M")
        if s.action == "switch":
            lines.append(
                f"  about {when}  {s.provider}: switch {s.from_account or '(none)'} -> {s.account} ({s.reason})"
            )
        elif s.action == "park":
            until = (
                dt.datetime.fromtimestamp(s.park_until, tz).strftime("%a %d %b %H:%M")
                if s.park_until is not None
                else "an unknown time"
            )
            lines.append(
                f"  about {when}  {s.provider}: park on {s.account} until {until} ({s.reason})"
            )
        else:
            lines.append(
                f"  about {when}  {s.provider}: resume on {s.account} ({s.reason})"
            )
    if not complete:
        lines.append("  (stopped early: too many events; the projection is incomplete)")
    return "\n".join(lines)
