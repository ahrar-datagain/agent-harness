"""The 24-hour projection: step through the coming events and ask the same `plan()` at each one.

Events are: the account in use reaching a limit at its measured rate, a window resetting, an `until` passing. The
account in use spends at the workload's measured rate (the % per hour of whichever account was in use); every other
account keeps its own measured drift (use on other machines). It assumes the same % per hour on every account, which
plans of different sizes do not have: it is labelled a projection, never a promise.
"""

import datetime as dt
from collections.abc import Mapping
from dataclasses import dataclass, replace

from harness_host.accounts.planner import InUse, allowance_s, plan, rate, usable_reading
from harness_host.accounts.policy import Policy
from harness_host.accounts.readings import Reading, ReadingBook, Status, Window

LABEL = (
    "projection (assumes the same % per hour on every account; plans differ in size)"
)
WEEK_S = 7 * 86400
FIVE_HOURS_S = 5 * 3600
# Each event moves time forward or switches once; at most a few per account per day. The bound only stops a bug from
# looping, and a projection that reaches it says so.
MAX_STEPS = 500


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


def project(
    policy: Policy,
    book: ReadingBook,
    in_use: Mapping[str, InUse],
    now: float,
    hours: float = 24.0,
) -> tuple[list[Step], bool]:
    """(steps, complete). `complete` is False if the step bound was reached."""
    allowance = allowance_s(policy)
    end = now + hours * 3600
    steps: list[Step] = []
    complete = True
    for p in policy.providers:
        if p.mode == "report":
            continue
        iu = in_use.get(p.name)
        if iu is None or not iu.certain:
            continue
        labels = [a.account for a in p.accounts]
        if iu.account is not None and iu.account not in labels:
            labels.append(iu.account)
        usable = {a: usable_reading(book, p.name, a, now, allowance) for a in labels}
        state: dict[str, list[Window]] = {
            a: list(r.windows) if r is not None else [] for a, r in usable.items()
        }
        readable = {a for a, r in usable.items() if r is not None}
        unreadable = [a for a in labels if a not in readable]
        workload = (
            {
                k: rate(book.series(p.name, iu.account), k) or 0.0
                for k in ("weekly", "five_hour")
            }
            if (iu.account is not None)
            else {"weekly": 0.0, "five_hour": 0.0}
        )
        drift = {
            a: {
                k: rate(book.series(p.name, a), k) or 0.0
                for k in ("weekly", "five_hour")
            }
            for a in labels
        }
        current = iu.account
        t = now
        parked = False
        single = replace(policy, providers=(p,))
        for _ in range(MAX_STEPS):
            synthetic = ReadingBook().add(
                Reading(p.name, a, Status.OK, t, "projection", tuple(state[a]))
                for a in labels
                if a in readable
            )
            # Carry the accounts with no usable reading as they are now (broken, unknown), so they are skipped too.
            synthetic = synthetic.add(
                r for a in unreadable if (r := book.latest(p.name, a)) is not None
            )
            result = plan(
                single, synthetic, {p.name: InUse(current, True, "projection")}, t
            )
            d = result.decision(p.name)
            if d is None:
                break
            if d.action == "switch" and d.account != current:
                steps.append(Step(t, p.name, "switch", d.account, current, d.reason))
                current = d.account
                parked = False
                continue
            if d.action == "park" and not parked:
                steps.append(
                    Step(t, p.name, "park", current, None, d.reason, d.park_until)
                )
                parked = True
            elif d.action == "resume" or (d.action == "stay" and parked):
                steps.append(Step(t, p.name, "resume", current, None, d.reason))
                parked = False
            # The next event.
            candidates: list[float] = [end]
            if result.next_event is not None and result.next_event > t:
                candidates.append(result.next_event)
            for a in labels:
                for w in state[a]:
                    if w.resets_at is not None and w.resets_at > t:
                        candidates.append(w.resets_at)
            if current is not None and current in state and not parked:
                reserve = next(
                    (x.reserve_pct for x in p.accounts if x.account == current), 0.0
                )
                for w in state[current]:
                    if w.scope is not None:
                        continue
                    r = workload.get(w.kind, 0.0)  # its own rate is the workload
                    limit = 100.0 - reserve if w.kind == "weekly" else 100.0
                    if r > 0 and w.used_pct < limit:
                        candidates.append(t + (limit - w.used_pct) / r * 3600)
            t_next = min(candidates)
            if t_next >= end:
                break
            dt_h = (t_next - t) / 3600
            for a in labels:
                spent = (
                    workload
                    if (a == current and not parked)
                    else {"weekly": 0.0, "five_hour": 0.0}
                )
                new: list[Window] = []
                for w in state[a]:
                    used = w.used_pct
                    if w.scope is None:
                        used = min(
                            100.0,
                            used
                            + (
                                spent.get(w.kind, 0.0)
                                + (drift[a].get(w.kind, 0.0) if a != current else 0.0)
                            )
                            * dt_h,
                        )
                    resets = w.resets_at
                    if resets is not None and resets <= t_next:
                        used = 0.0
                        resets = (
                            resets + WEEK_S
                            if w.kind == "weekly"
                            else (
                                t_next + FIVE_HOURS_S
                                if w.kind == "five_hour" and a == current
                                else None
                            )
                        )
                    new.append(Window(w.kind, used, resets, w.scope))
                state[a] = new
            t = t_next
        else:
            complete = False
    steps.sort(key=lambda s: s.at)
    return steps, complete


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
