"""The planner on readings built here, one test per known-bad case in the accounts design.

Each case is also run through `naive_plan`, a hand-written one-step switcher (switch at a fixed threshold, then wait on the one next
account, end when someone switches by hand), and must come out differently there: that is its red calibration.
"""

import datetime as dt
import random
from dataclasses import replace
from pathlib import Path

import pytest

from harness_host.accounts.planner import (
    OUTSIDE,
    InUse,
    Nudge,
    ParentReport,
    Plan,
    ThreadState,
    after_switch,
    next_qualifying_reset,
    plan,
    rate,
)
from harness_host.accounts.policy import (
    AccountPolicy,
    Policy,
    PolicyKeeper,
    ProviderPolicy,
)
from harness_host.accounts.projection import project
from harness_host.accounts.readings import Reading, ReadingBook, Status, Window

NOW = 1_900_000_000.0
H = 3600.0
A, B, C = "<account-A>", "<account-B>", "<account-C>"
FAR = NOW + 3 * 24 * H


def acct(
    name: str, reserve: float = 0, min_room: float = 0, until_at: float | None = None
) -> AccountPolicy:
    return AccountPolicy(name, reserve, min_room, None, until_at)


def pol(*accounts: AccountPolicy, none: str = "park", check_s: int = 300) -> Policy:
    return Policy(
        check_s=check_s,
        wake_after_reset_s=120,
        providers=(ProviderPolicy("claude", "switch", none, accounts),),
        tz=dt.UTC,
    )


def ok(
    name: str,
    weekly: float,
    resets: float = FAR,
    at: float = NOW,
    five: float | None = None,
) -> Reading:
    windows = [Window("weekly", weekly, resets)]
    if five is not None:
        windows.append(Window("five_hour", five, at + 2 * H))
    return Reading("claude", name, Status.OK, at, "test", tuple(windows))


def bad(
    name: str,
    status: Status,
    cause: str | None = None,
    at: float = NOW,
    *,
    asked: bool = True,
) -> Reading:
    return Reading("claude", name, status, at, "test", cause=cause, asked=asked)


def book(*checks: list[Reading]) -> ReadingBook:
    b = ReadingBook()
    for readings in checks:
        b = b.add(readings)
    return b


def using(name: str | None, certain: bool = True) -> dict[str, InUse]:
    return {"claude": InUse(name, certain, "test")}


def act(result: Plan) -> tuple[str, str | None]:
    d = result.decision("claude")
    assert d is not None
    return d.action, d.account


def causes(result: Plan) -> set[tuple[str | None, str]]:
    return {(a.account, a.cause) for a in result.alerts}


# ---- the foil: a hand-written one-step switcher ----


def naive_plan(
    source: str, target: str, threshold: float, b: ReadingBook, in_use: str | None
) -> tuple[str, str | None]:
    """A one-step switcher (FROM, TO, PERCENT): ends on a hand switch, waits while either reading is missing, switches once
    FROM reaches PERCENT, and never looks past TO."""
    if in_use != source:
        return "end", None

    def weekly(name: str) -> float | None:
        r = b.latest("claude", name)
        if r is None or r.status is not Status.OK:
            return None
        return next((w.used_pct for w in r.windows if w.kind == "weekly"), 0.0)

    used, room = weekly(source), weekly(target)
    if used is None or room is None:
        return "wait", target
    if used < threshold:
        return "stay", source
    if room >= 100:
        return "wait", target
    return "switch", target


# ---- the known-bad cases ----


def test_no_reading_twice_is_broken_and_skipped() -> None:
    p = pol(acct(A, 10), acct(B), acct(C))
    b = book(
        [
            ok(A, 90, at=NOW - 300),
            bad(B, Status.NO_READING, "upstream_no_answer", NOW - 300),
            ok(C, 20, at=NOW - 300),
        ],
        [ok(A, 95), bad(B, Status.NO_READING, "upstream_no_answer"), ok(C, 20)],
    )
    result = plan(p, b, using(A), NOW)
    assert act(result) == ("switch", C)
    assert (B, "no_reading_twice") in causes(result)
    assert naive_plan(A, B, 90, b, A) == ("wait", B)  # red: waits on B forever


def test_one_missing_reading_is_never_waited_on() -> None:
    p = pol(acct(A, 10), acct(B), acct(C))
    b = book([ok(A, 95), bad(B, Status.NO_READING, "upstream_no_answer"), ok(C, 20)])
    result = plan(p, b, using(A), NOW)
    assert act(result) == ("switch", C)
    assert (B, "no_reading_twice") not in causes(result)
    assert naive_plan(A, B, 90, b, A) == ("wait", B)


def test_not_asked_is_never_broken() -> None:
    p = pol(acct(A, 10), acct(B), acct(C))
    checks = [
        [
            ok(A, 95, at=NOW - k * 300),
            bad(B, Status.NO_READING, "nothing_cached", NOW - k * 300, asked=False),
        ]
        for k in (2, 1, 0)
    ]
    b = book(*checks)
    result = plan(p, b, using(A), NOW)
    assert (B, "no_reading_twice") not in causes(result)
    assert act(result) == (
        "park",
        A,
    )  # C has no reading at all; B unknown: nothing has known room


def test_401_and_invalid_grant_skipped_within_one_check() -> None:
    p = pol(acct(A, 10), acct(B), acct(C))
    for cause in ("usage_401", "sign_in_refused"):
        b = book(
            [ok(A, 50, at=NOW - 300), ok(B, 5, at=NOW - 300), ok(C, 20, at=NOW - 300)],
            [ok(A, 95), bad(B, Status.AUTH_BROKEN, cause), ok(C, 20)],
        )
        result = plan(p, b, using(A), NOW)
        assert act(result) == ("switch", C)
        assert (B, "auth_broken") in causes(result)
        assert naive_plan(A, B, 90, b, A) != ("switch", C)


def test_429_and_503_keep_the_last_reading_for_two_checks() -> None:
    p = pol(acct(A, 10), acct(B), acct(C))
    for cause in ("rate_limited_429", "source_busy"):
        b = book(
            [ok(A, 95, at=NOW - 300), ok(B, 10, at=NOW - 300)],
            [bad(A, Status.RATE_LIMITED, cause), ok(B, 10)],
        )
        result = plan(p, b, using(A), NOW)
        assert act(result) == ("switch", B)  # A's stale 95% still counts
        assert not any(c == "auth_broken" for _, c in causes(result))
        assert naive_plan(A, B, 90, b, A) == (
            "wait",
            B,
        )  # red: "no reading; nothing done"


def test_a_reading_older_than_two_checks_is_not_used() -> None:
    p = pol(acct(A, 10), acct(B))
    old = NOW - 3 * 300 - 61
    b = book(
        [ok(A, 95, at=old), ok(B, 10)],
        [bad(A, Status.RATE_LIMITED, "source_busy"), ok(B, 10)],
    )
    result = plan(p, b, using(A), NOW)
    assert act(result) == ("stay", A)
    assert (A, "in_use_no_reading") in causes(result)


def test_unknown_outcome_is_skipped_and_alerted() -> None:
    p = pol(acct(A, 10), acct(B), acct(C))
    b = book(
        [ok(A, 90, at=NOW - 300), ok(B, 5, at=NOW - 300), ok(C, 30, at=NOW - 300)],
        [
            ok(A, 95),
            bad(B, Status.UNKNOWN_OUTCOME, "refresh_outcome_unknown"),
            ok(C, 30),
        ],
    )
    result = plan(p, b, using(A), NOW)
    assert act(result) == ("switch", C)
    assert (B, "unknown_outcome") in causes(result)
    assert naive_plan(A, B, 90, b, A) != ("switch", C)


def test_a_switch_by_hand_is_adopted() -> None:
    p = pol(acct(A, 10), acct(B, 10), acct(C, 10))
    b = book([ok(A, 30), ok(B, 50), ok(C, 95)])
    result = plan(p, b, using(C), NOW)
    assert act(result) == ("switch", A)  # after C comes A again (wrap-around)
    assert naive_plan(A, B, 90, b, C) == ("end", None)  # red: the switcher ends
    assert act(plan(p, book([ok(A, 30), ok(B, 50), ok(C, 40)]), using(C), NOW)) == (
        "stay",
        C,
    )


def test_an_account_outside_the_policy_is_adopted() -> None:
    p = pol(acct(A), acct(B))
    b = book([ok(OUTSIDE, 100), ok(A, 10), ok(B, 10)])
    result = plan(p, b, using(OUTSIDE), NOW)
    assert act(result) == ("switch", A)
    assert (None, "in_use_not_in_policy") in causes(result)


def test_a_reset_during_a_park_wakes_and_is_used() -> None:
    p = pol(acct(A), acct(B), acct(C))
    b = book(
        [
            ok(A, 100, resets=NOW + 10 * H),
            ok(B, 100, resets=NOW + 60),
            ok(C, 100, resets=NOW + 20 * H),
        ]
    )
    parked = plan(p, b, using(A), NOW)
    assert act(parked) == ("park", A)
    assert parked.next_wake == NOW + 60 + 120 and parked.wake_reason == "reset"
    later = plan(p, b, using(A), NOW + 180)
    assert act(later) == ("switch", B)
    d = later.decision("claude")
    assert d is not None and d.confirmed is False
    assert naive_plan(A, B, 90, b, A) == ("wait", B)  # red: B still reads 100%


def test_every_account_used_up_parks_with_the_earliest_reset() -> None:
    p = pol(acct(A, 10), acct(B, 10), acct(C, 10))
    b = book(
        [
            ok(A, 95, resets=NOW + 9 * H),
            ok(B, 91, resets=NOW + 4 * H),
            ok(C, 99, resets=NOW + 7 * H),
        ]
    )
    result = plan(p, b, using(A), NOW)
    d = result.decision("claude")
    assert d is not None and d.action == "park" and d.park_until == NOW + 4 * H
    assert any(
        a.cause == "none_has_room" and a.earliest_reset == NOW + 4 * H
        for a in result.alerts
    )
    assert naive_plan(A, B, 90, b, A) == (
        "switch",
        B,
    )  # red: switches onto a used-up account


def test_spend_reserves_when_nothing_else_has_room() -> None:
    p = pol(acct(A, 10), acct(B, 10), none="spend_reserves")
    b = book([ok(A, 100, resets=NOW + 9 * H), ok(B, 93)])
    assert act(plan(p, b, using(A), NOW)) == ("switch", B)
    b2 = book([ok(A, 95), ok(B, 100)])
    assert act(plan(p, b2, using(A), NOW)) == ("stay", A)


def test_reserves_until_and_min_room() -> None:
    p = pol(acct(A, 20), acct(B), acct(C))
    b = book([ok(A, 85), ok(B, 10), ok(C, 10)])
    assert act(plan(p, b, using(A), NOW)) == ("switch", B)
    assert naive_plan(A, B, 95, b, A) == ("stay", A)  # red: no reserve
    p2 = pol(acct(A, until_at=NOW - 1), acct(B), acct(C))
    result = plan(p2, book([ok(A, 10), ok(B, 10), ok(C, 10)]), using(A), NOW)
    assert act(result) == ("switch", B)
    until_decision = result.decision("claude")
    assert until_decision is not None and until_decision.reason == "in_use_until_passed"
    assert naive_plan(A, B, 95, book([ok(A, 10), ok(B, 10)]), A) == ("stay", A)
    p3 = pol(acct(A, 10), acct(B, min_room=10), acct(C))
    assert act(plan(p3, book([ok(A, 95), ok(B, 97), ok(C, 50)]), using(A), NOW)) == (
        "switch",
        C,
    )


def test_until_wakes_the_planner_at_the_cut_off() -> None:
    p = pol(acct(A, until_at=NOW + 100), acct(B))
    result = plan(p, book([ok(A, 10), ok(B, 10)]), using(A), NOW)
    assert act(result) == ("stay", A)
    assert result.next_wake == NOW + 100 and result.wake_reason == "until"


def _write(path: Path, accounts: list[str], extra: str = "") -> None:
    body = 'schema = "agent-harness/accounts/1"\ntimezone = "UTC"\n[claude]\nmode = "switch"\n'
    for name in accounts:
        body += f'[[claude.accounts]]\naccount = "{name}"\nreserve_pct = 10\n'
    path.write_text(body + extra)


def test_a_policy_edit_mid_run_replans(tmp_path: Path) -> None:
    f = tmp_path / "accounts.toml"
    _write(f, [A, B, C])
    keeper = PolicyKeeper(f)
    assert keeper.reload().status == "loaded"
    b = book([ok(A, 95), ok(B, 10), ok(C, 10)])
    assert keeper.policy is not None and act(plan(keeper.policy, b, using(A), NOW)) == (
        "switch",
        B,
    )
    _write(f, [A, C, B])
    assert keeper.reload().status == "loaded"
    assert act(plan(keeper.policy, b, using(A), NOW)) == ("switch", C)
    assert naive_plan(A, B, 90, b, A) == (
        "switch",
        B,
    )  # red: the switcher was written for the old order


def test_an_invalid_edit_keeps_the_last_valid_policy(tmp_path: Path) -> None:
    import tomllib

    f = tmp_path / "accounts.toml"
    _write(f, [A, B])
    keeper = PolicyKeeper(f)
    keeper.reload()
    first = keeper.policy
    _write(f, [A, A, C], extra="surprise = 1\n")
    reload = keeper.reload()
    assert reload.status == "invalid" and keeper.policy is first
    assert {p.code for p in reload.problems} == {"account_duplicate", "unknown_key"}
    assert all(A not in p.render() for p in reload.problems)  # value-free
    assert (
        keeper.reload() == reload
    )  # the alert stays active, deduplicated by the runner
    naive = [a["account"] for a in tomllib.loads(f.read_text())["claude"]["accounts"]]
    assert naive == [A, A, C]  # red: a loader without validation applies the edit


def test_a_stopped_child_is_reported_to_its_parent_never_nudged() -> None:
    threads = [
        ThreadState("top-1", None, "run-1", True, NOW),
        ThreadState("child-1", "top-1", "run-2", True, NOW),
        ThreadState("top-2", None, "run-3", False, None),
    ]
    out = after_switch(threads, to_account=B)
    assert out == (Nudge("top-1", "run-1"), ParentReport("top-1", "child-1", NOW, B))
    naive = [t.thread_id for t in threads if t.newest_run_failed_on_limit]
    assert "child-1" in naive  # red: today's tool nudged a delegated child once
    assert after_switch(
        threads, to_account=B, already=frozenset({("top-1", "run-1")})
    ) == (ParentReport("top-1", "child-1", NOW, B),)


def naive_confirm_plan(
    p: Policy, b: ReadingBook, in_use: str, now: float
) -> tuple[str, str | None]:
    """A planner that resumes only on a fresh reading that shows room (R8 as first written)."""
    latest = b.latest("claude", in_use)
    if latest is None or latest.status is not Status.OK:
        return "park", in_use
    return act(plan(p, b, using(in_use), now))


def test_in_use_unreadable_while_parked_resumes_at_the_reset() -> None:
    p = pol(acct(A), acct(B), acct(C))
    reset = NOW + 600
    b = book(
        [
            ok(A, 100, resets=reset, at=NOW - 2 * H),
            ok(B, 100, resets=FAR),
            ok(C, 100, resets=FAR),
        ]
    )
    for k in range(1, 4):
        b = b.add(
            [bad(A, Status.IN_USE_UNREADABLE, "t3_usage_stale", NOW - 2 * H + k * 300)]
        )
    before = plan(p, b, using(A), NOW)
    assert act(before) == ("park", A)
    assert before.next_event == reset + 120
    after = plan(p, b, using(A), reset + 120)
    assert act(after) == ("resume", A)
    assert not any(a.cause in ("auth_broken", "no_reading_twice") for a in after.alerts)
    for k in range(
        10
    ):  # red: the confirm-waiting planner stays parked, check after check
        assert naive_confirm_plan(p, b, A, reset + 120 + k * 300) == ("park", A)


def test_uncertain_in_use_only_alerts() -> None:
    p = pol(acct(A), acct(B))
    result = plan(p, book([ok(A, 99), ok(B, 0)]), using(None, certain=False), NOW)
    assert act(result) == ("alert", None)
    assert (None, "in_use_uncertain") in causes(result)


def test_unknown_to_tools_is_skipped_not_broken() -> None:
    p = pol(acct(A, 10), acct(B), acct(C))
    result = plan(
        p,
        book([ok(A, 95), bad(B, Status.NO_READING, "unknown_to_tools"), ok(C, 5)]),
        using(A),
        NOW,
    )
    assert act(result) == ("switch", C)
    assert (B, "unknown_to_tools") in causes(result)


def test_a_full_five_hour_window_blocks_until_its_reset() -> None:
    p = pol(acct(A), acct(B))
    result = plan(p, book([ok(A, 20, five=100), ok(B, 10)]), using(A), NOW)
    assert act(result) == ("switch", B)


def test_rate_from_reading_deltas() -> None:
    series = (ok(A, 10, at=NOW - 600), ok(A, 12, at=NOW - 300), ok(A, 14, at=NOW))
    assert rate(series, "weekly") == 4 / 600 * 3600
    after_reset = (
        ok(A, 90, at=NOW - 600, resets=NOW - 300),
        ok(A, 1, at=NOW - 300),
        ok(A, 2, at=NOW),
    )
    assert rate(after_reset, "weekly") == 1 / 300 * 3600


def test_projection_switches_when_the_account_fills_and_at_until() -> None:
    p = pol(acct(A, 10), acct(B), acct(C))
    b = book(
        [ok(A, 70, at=NOW - 3600), ok(B, 0), ok(C, 0)], [ok(A, 80), ok(B, 0), ok(C, 0)]
    )
    steps, complete = project(p, b, using(A), NOW, 24)
    assert complete
    first = steps[0]
    assert (
        first.action == "switch"
        and first.account == B
        and abs(first.at - (NOW + 3600)) < 1
    )
    p2 = pol(acct(A, until_at=NOW + 1800), acct(B), acct(C))
    steps2, _ = project(p2, book([ok(A, 10), ok(B, 0), ok(C, 0)]), using(A), NOW, 24)
    assert (
        steps2[0].action == "switch"
        and steps2[0].at == NOW + 1800
        and steps2[0].account == B
    )


def naive_rank_by_rotation(
    p: Policy, b: ReadingBook, in_use: str, now: float
) -> str | None:
    """Ranks candidates by order alone, a reset passed by the clock counting the same as a fresh reading."""
    from harness_host.accounts.planner import room

    claude = p.providers[0]
    start = (claude.index_of(in_use) or 0) + 1
    for k in range(len(claude.accounts) - 1):
        a = claude.accounts[(start + k) % len(claude.accounts)]
        r = b.latest("claude", a.account)
        if r is not None and room(r.windows, r.blocked, a.reserve_pct, now)[0] > 0:
            return a.account
    return None


def test_a_confirmed_candidate_ranks_before_a_reset_passed_by_the_clock() -> None:
    p = pol(acct(A, 10), acct(B), acct(C))
    b = book([ok(A, 95), ok(B, 100, resets=NOW - 60, at=NOW - 120), ok(C, 50)])
    d = plan(p, b, using(A), NOW).decision("claude")
    assert d is not None and (d.action, d.account, d.confirmed, d.basis) == (
        "switch",
        C,
        True,
        "reading",
    )
    assert (
        naive_rank_by_rotation(p, b, A, NOW) == B
    )  # red: picks the account only the clock says has room
    only = book(
        [ok(A, 95), ok(B, 100, resets=NOW - 60, at=NOW - 120), ok(C, 100, resets=FAR)]
    )
    d2 = plan(p, only, using(A), NOW).decision("claude")
    assert d2 is not None and (d2.account, d2.confirmed, d2.basis) == (
        B,
        False,
        "reset_passed_by_clock",
    )


def test_projection_reaches_a_late_cutoff_after_staggered_idle_resets() -> None:
    labels = [f"acct-{i}" for i in range(999)]
    cutoff = NOW + 23 * H
    p = pol(acct(A, until_at=cutoff), *(acct(label) for label in labels))
    b = book(
        [
            ok(A, 10),
            *(ok(label, 100, resets=NOW + i + 1) for i, label in enumerate(labels)),
        ]
    )
    steps, complete = project(p, b, using(A), NOW)
    assert complete
    assert [(s.at, s.action, s.account) for s in steps] == [
        (cutoff, "switch", labels[0])
    ]


def test_projection_can_make_more_than_five_hundred_real_switches() -> None:
    labels = [f"acct-{i}" for i in range(601)]
    p = pol(*(acct(label, until_at=NOW + i + 1) for i, label in enumerate(labels)))
    b = book([ok(label, 20) for label in labels])
    steps, complete = project(p, b, using(labels[0]), NOW)
    assert complete
    assert [s.account for s in steps if s.action == "switch"] == labels[1:]
    assert (steps[-1].action, steps[-1].at) == ("park", NOW + len(labels))


def test_spending_reserves_ignores_an_unrelated_reset() -> None:
    p = pol(acct(A, 10), acct(B), none="spend_reserves")
    windows = (Window("weekly", 92, FAR), Window("five_hour", 30, NOW - 1))
    b = book([Reading("claude", A, Status.OK, NOW - 60, "test", windows), ok(B, 100)])
    d = plan(p, b, using(A), NOW).decision("claude")
    assert d is not None
    assert (d.action, d.reason, d.basis, d.confirmed, d.room_pct) == (
        "stay",
        "spending_reserves",
        "reading",
        True,
        8,
    )


def test_projection_spends_the_reserve_then_parks() -> None:
    p = pol(acct(A, 10), acct(B), none="spend_reserves")
    b = book([ok(A, 88, at=NOW - H)], [ok(A, 92), ok(B, 100)])
    steps, complete = project(p, b, using(A), NOW)
    assert complete
    assert [(s.action, s.at, s.account) for s in steps] == [("park", NOW + 2 * H, A)]
    # As soon as another account regains ordinary room, leave the reserve.
    b = book([ok(A, 88, at=NOW - H)], [ok(A, 92), ok(B, 100, NOW + H)])
    steps, complete = project(p, b, using(A), NOW)
    assert complete and (steps[0].action, steps[0].at, steps[0].account) == (
        "switch",
        NOW + H,
        B,
    )


def test_equal_reset_times_use_policy_rotation() -> None:
    p = pol(acct(A), acct(B), acct(C))
    b = book([ok(A, 100), ok(B, 100, NOW + H), ok(C, 100, NOW + H)])
    assert act(plan(p, b, using(A), NOW)) == ("park", A)
    steps, complete = project(p, b, using(A), NOW)
    assert complete and [(s.action, s.account, s.at) for s in steps] == [
        ("park", A, NOW),
        ("switch", B, NOW + H),
    ]


def test_single_account_parks_and_resumes_without_switching() -> None:
    p = pol(acct(A))
    b = book([ok(A, 100, NOW + H)])
    assert act(plan(p, b, using(A), NOW)) == ("park", A)
    steps, complete = project(p, b, using(A), NOW)
    assert complete and [(s.action, s.account, s.at) for s in steps] == [
        ("park", A, NOW),
        ("resume", A, NOW + H),
    ]


def test_projection_rechecks_idle_drift_expiry_and_confirmation_before_rotating() -> (
    None
):
    p = pol(
        acct(A, until_at=NOW + H),
        acct(B),
        acct(C),
        acct("acct-d", until_at=NOW + 60),
        acct("acct-e"),
    )
    b = book(
        [ok(B, 80, at=NOW - H)],
        [
            ok(A, 10),
            ok(B, 95),
            ok(C, 100, resets=NOW + 300),
            ok("acct-d", 10),
            ok("acct-e", 50),
        ],
    )
    steps, complete = project(p, b, using(A), NOW)
    assert complete and [(s.at, s.account) for s in steps] == [(NOW + H, "acct-e")]


def test_projection_crosses_the_reserve_boundary_before_exhaustion() -> None:
    p = pol(acct(A, 10), acct(B), none="spend_reserves")
    b = book([ok(A, 82, at=NOW - H)], [ok(A, 86), ok(B, 100)])
    steps, complete = project(p, b, using(A), NOW)
    assert complete and [(s.action, s.at) for s in steps] == [("park", NOW + 3.5 * H)]
    b = b.add([ok(B, 5)])
    steps, complete = project(p, b, using(A), NOW)
    assert complete and (steps[0].action, steps[0].account, steps[0].at) == (
        "switch",
        B,
        NOW + H,
    )


def test_permanent_blocker_cannot_wake_on_another_window() -> None:
    windows = (Window("weekly", 100), Window("five_hour", 20, NOW + H))
    b = book([ok(A, 100, NOW + 10 * H), replace(ok(B, 100), windows=windows)])
    p = pol(acct(A), acct(B))
    live = plan(p, b, using(A), NOW)
    steps, complete = project(p, b, using(A), NOW)
    assert complete and live.decisions[0].park_until == NOW + 10 * H
    assert steps[0].park_until == live.decisions[0].park_until
    assert [(s.at, s.action) for s in steps] == [
        (NOW, "park"),
        (NOW + 10 * H, "resume"),
    ]


def test_parked_account_with_no_possible_reset_stays_asleep() -> None:
    from unittest.mock import patch

    from harness_host.accounts import projection
    from harness_host.accounts.planner import decide

    windows = (Window("weekly", 100), Window("five_hour", 20, NOW + H))
    b = book([replace(ok(A, 100), windows=windows)])
    p = pol(acct(A))
    assert plan(p, b, using(A), NOW).decisions[0].park_until is None
    with patch.object(projection, "decide", wraps=decide) as decisions:
        steps, complete = project(p, b, using(A), NOW)
    assert complete and len(steps) == decisions.call_count == 1
    assert steps[0].action == "park" and steps[0].park_until is None


def test_parked_time_does_not_restart_a_five_hour_window() -> None:
    p = pol(acct(A))
    windows = (Window("weekly", 100, NOW + 2 * H), Window("five_hour", 20, NOW + H))
    previous = replace(windows[1], used_pct=4)
    b = book(
        [replace(ok(A, 100, at=NOW - H), windows=(windows[0], previous))],
        [replace(ok(A, 100), windows=windows)],
    )
    steps, complete = project(p, b, using(A), NOW, 10)
    assert complete
    assert [(s.action, s.at) for s in steps] == [
        ("park", NOW),
        ("resume", NOW + 2 * H),
        ("park", NOW + 8.25 * H),
    ]


@pytest.mark.parametrize(
    ("reserve", "minimum", "expected"),
    [(100, 0, None), (80, 21, None), (80, 20, NOW + 60)],
)
def test_reset_must_leave_positive_room_and_meet_the_minimum(
    reserve: float, minimum: float, expected: float | None
) -> None:
    windows = (Window("weekly", 90, NOW + 60),)
    assert (
        next_qualifying_reset(windows, False, reserve, NOW, minimum, None) == expected
    )


def test_impossible_weekly_limit_still_blocks_after_its_reset() -> None:
    weekly = Window("weekly", 90, NOW - 1)
    short = Window("five_hour", 100, NOW + 60)
    assert next_qualifying_reset((weekly, short), False, 80, NOW, 21, None) is None
    scoped = replace(weekly, scope="model")
    assert next_qualifying_reset((scoped, short), False, 80, NOW, 21, None) == NOW + 60


def test_minimum_room_wakes_only_when_the_target_can_qualify() -> None:
    p = pol(acct(A), acct(B, min_room=15))
    b = book(
        [
            ok(A, 100),
            replace(
                ok(B, 90),
                windows=(
                    Window("weekly", 90, NOW + 60),
                    Window("five_hour", 95, NOW + 90),
                    Window("other", 10, NOW + 10),
                ),
            ),
        ]
    )
    live = plan(p, b, using(A), NOW)
    assert live.decisions[0].park_until == NOW + 90
    assert live.next_event == live.next_wake == NOW + 210
    steps, _ = project(p, b, using(A), NOW)
    assert steps[0].park_until == NOW + 90
    assert steps[1].at == NOW + 90 and steps[1].account == B
    assert act(plan(p, b, using(B), NOW)) == ("stay", B)


def test_explicit_block_wakes_at_first_general_reset() -> None:
    p = pol(acct(A), acct(B))
    b = book(
        [
            ok(A, 100),
            replace(
                ok(B, 10),
                blocked=True,
                windows=(
                    Window("weekly", 10, NOW + 80),
                    Window("five_hour", 20, NOW + 60),
                    Window("weekly", 90, NOW + 20, "model"),
                ),
            ),
        ]
    )
    live = plan(p, b, using(A), NOW)
    assert live.decisions[0].park_until == NOW + 60
    assert live.next_event == live.next_wake == NOW + 180
    steps, _ = project(p, b, using(A), NOW)
    assert steps[0].park_until == NOW + 60 and steps[1].account == B
    assert not plan(p, b, using(A), NOW + 60).decisions[0].confirmed


def test_reset_after_policy_cutoff_cannot_qualify() -> None:
    p = pol(acct(A), acct(B, until_at=NOW + 60))
    b = book([ok(A, 100), ok(B, 100, NOW + 60)])
    live = plan(p, b, using(A), NOW)
    assert live.next_event == FAR + 120 and live.decisions[0].park_until == FAR
    steps, _ = project(p, b, using(A), NOW)
    assert steps[0].park_until == FAR


def test_idle_drift_before_reset_is_independent_of_inspection_time() -> None:
    p = pol(acct(A, until_at=NOW + 4 * H), acct(B), acct(C))
    reset = NOW + 3 * H
    targets: list[str | None] = []
    for unrelated_reset in (None, 20):
        b = book(
            [ok(B, 20, resets=reset, at=NOW - H)],
            [ok(A, 10, five=unrelated_reset), ok(B, 50, resets=reset), ok(C, 10)],
        )
        steps, complete = project(p, b, using(A), NOW, 5)
        assert complete and steps[0].at == NOW + 4 * H
        targets.append(steps[0].account)
    # B fills before its reset. Only C has room confirmed by a reading.
    assert targets == [C, C]


def test_projection_matches_live_planner_with_idle_drift_and_missing_resets() -> None:
    """Compare initial parks and forced rotations against independently aged readings."""
    rng = random.Random(6751)
    cutoff = NOW + 4 * H
    mismatches: list[tuple[int, float, object, object]] = []
    for trial in range(300):
        policies = [acct(A, until_at=cutoff)]
        previous: list[Reading] = []
        initial: list[Reading] = []
        aged: list[Reading] = []
        for i in range(rng.randint(1, 6)):
            label = f"acct-{i}"
            policies.append(
                acct(
                    label,
                    reserve=rng.choice([0, 10, 25]),
                    min_room=rng.choice([0, 10, 30]),
                )
            )
            prior: list[Window] = []
            start: list[Window] = []
            end: list[Window] = []
            for kind in ("weekly", "five_hour"):
                used = rng.choice([25, 50, 80, 95, 100])
                drift = rng.choice([0, 5, 15, 25])
                reset = rng.choice([None, NOW + H, NOW + 3 * H, NOW + 6 * H, FAR])
                prior.append(Window(kind, used - drift, reset))
                start.append(Window(kind, used, reset))
                if reset is not None and reset <= cutoff:
                    # Present the pre-reset peak as a passed window and the
                    # subsequent usage as a new window to the live planner.
                    end.append(
                        Window(kind, min(100, used + drift * (reset - NOW) / H), reset)
                    )
                    following = reset + 7 * 24 * H if kind == "weekly" else None
                    end.append(
                        Window(kind, min(100, drift * (cutoff - reset) / H), following)
                    )
                else:
                    end.append(Window(kind, min(100, used + 4 * drift), reset))
            previous.append(replace(ok(label, 0, at=NOW - H), windows=tuple(prior)))
            initial.append(replace(ok(label, 0), windows=tuple(start)))
            aged.append(replace(ok(label, 0, at=cutoff), windows=tuple(end)))
        p = pol(*policies, none=rng.choice(["park", "spend_reserves"]))
        for when, readings in ((NOW, initial), (cutoff, aged)):
            current = ok(A, 100 if when == NOW else 10)
            inputs = book(previous, [current, *initial])
            fresh = book([replace(current, observed_at=when), *readings])
            d = plan(p, fresh, using(A), when).decisions[0]
            steps, complete = project(p, inputs, using(A), NOW, 4.5)
            assert complete
            expected = (when, d.action, d.account, d.park_until)
            first = steps[0]
            actual = (first.at, first.action, first.account, first.park_until)
            if actual != expected:
                mismatches.append((trial, when, expected, actual))
    assert not mismatches, (len(mismatches), mismatches[:3])
