"""Untrusted exits, actual store ordering, and independent approval of a test floor."""

import datetime as dt
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from harness_core import clock, leak, paths
from harness_core import decisions as d
from harness_core.errors import HarnessError
from harness_evidence import pytest_events as events
from harness_evidence import run, workspace

ARGV = (sys.executable, "-m", "pytest", "-q")
FILES = {"test_synthetic.py": ("100644", "a" * 40)}
SNAP = workspace.Snapshot("1" * 40, "2" * 40, "3" * 64, FILES, "4" * 64, False)
EXPIRES = clock.utc_stamp(100 * 10**9)


def recorder(tmp_path: Path) -> Any:
    from harness_evidence.receipts import Recorder

    store = d.DecisionStore(
        paths.resolve({"HOME": str(tmp_path)}),
        "a" * 64,
        "b" * 64,
        clock=clock.ManualClock(30 * 10**9),
        denylist=leak.Denylist.empty(),
        tz=dt.UTC,
    )
    return Recorder(store, "c" * 64, "d" * 64, "e" * 64, "f" * 64)


def report(
    *results: str, labels: tuple[str, ...] | None = None, controls: str = "a" * 64
) -> events.Report:
    names = (
        labels
        if labels is not None
        else tuple(f"example_{i}" for i in range(len(results)))
    )
    attempts = tuple(
        events.Attempt(
            k,
            1,
            outcome,
            True,
            ("passed", outcome, "passed"),
            1,
            int(outcome == "passed"),
            True,
        )
        for k, outcome in zip(names, results, strict=True)
    )
    return events.Report(
        "9.2.0",
        controls,
        (),
        (),
        names,
        names,
        (),
        (),
        attempts,
        0,
        int(any(v == "failed" for v in results)),
        False,
        1,
        0,
        "e" * 64,
        ("python",) * len(names),
    )


def execution(r: events.Report) -> run.Execution:
    return run.Execution(
        clock.utc_stamp(30 * 10**9),
        clock.utc_stamp(30 * 10**9),
        r.exit,
        r.exit,
        "exit",
        True,
        run.runtime(ARGV),
        r,
        None,
    )


def approve(book: Any, count: int = 2) -> Any:
    plan = replace(report(*(["passed"] * count)), attempts=())
    return book.approve(ARGV, SNAP, plan, timeout=60, expires=EXPIRES)


@pytest.mark.parametrize(
    ("results", "approved", "whole"),
    [
        (("passed", "passed"), True, True),
        (("passed", "skipped"), False, False),
        (("passed", "xpass"), False, False),
        (("passed",), False, False),
        (("passed", "passed", "passed"), True, True),
        (("passed", "passed", "skipped"), True, False),
        (("passed", "passed", "xfail"), True, False),
        (("passed", "passed", "failed"), False, False),
    ],
    ids=[
        "clean",
        "skip",
        "xpass",
        "missing",
        "new",
        "new-skip",
        "new-xfail",
        "new-fail",
    ],
)
def test_scoped_result(
    tmp_path: Path, results: tuple[str, ...], approved: bool, whole: bool
) -> None:
    observed = report(*results)
    book = recorder(tmp_path)
    approve(book)
    started = book.begin(SNAP)
    wrote = book.finish(started, execution(observed))
    latest = book.latest()
    assert latest == wrote
    assert latest.approved_pass is approved
    assert (latest.outcome.verdict == "allow") == whole
    assert len(latest.plan.cases) == 2
    assert latest.result.approved_inventory == latest.plan.inventory
    assert (latest.result.run_inventory != latest.plan.inventory) == (len(results) > 2)
    assert latest.result.status == observed.exit
    assert len(latest.extra) == max(0, len(results) - 2)
    assert len(book.begin(SNAP).approval.plan.cases) == 2


def test_late_finish_cannot_overwrite_and_renewal_differs_from_reissue(
    tmp_path: Path,
) -> None:
    book = recorder(tmp_path)
    grant = approve(book)
    early = book.begin(SNAP)
    late = book.begin(SNAP)
    assert book.latest().unfinished
    newer = book.finish(late, execution(report("passed", "skipped")))
    book.finish(early, execution(report("passed", "passed")))
    assert book.latest() == newer and not newer.approved_pass
    db = book.store
    db.invalidate(
        grant.pin.ref,
        "revoked",
        expected_revision=1,
        event_id="d" * 32,
        sequence=2,
        provenance=d.Provenance(
            "person", "2" * 64, "3" * 64, "4" * 64, "person", "5" * 64
        ),
    )
    approve(book)
    with pytest.raises(HarnessError):
        book.latest()


def test_clean_renewal_and_expiry_only_allow_dated_history(tmp_path: Path) -> None:
    book = recorder(tmp_path)
    approve(book)
    first = book.begin(SNAP)
    book.finish(first, execution(report("passed", "passed")))
    approve(book)
    assert book.latest().dated
    with pytest.raises(HarnessError):
        book.current(first)
    book.store.clock.set(100 * 10**9)
    with pytest.raises(HarnessError):
        book.begin(SNAP)


@pytest.mark.parametrize(
    "reason",
    [
        "rename",
        "filtered",
        "lost",
        "duplicated",
        "changed_control",
        "not_finished",
        "foreign",
        "clock",
        "nonzero",
    ],
)
def test_adverse_input_beats_passed_attempts(tmp_path: Path, reason: str) -> None:
    book = recorder(tmp_path)
    approve(book)
    r = report("passed", "passed")
    if reason == "rename":
        r = report("passed", "passed", labels=("example_0", "new"))
    if reason == "filtered":
        r = replace(
            r,
            selected=r.selected[:1],
            deselected=r.selected[1:],
            attempts=r.attempts[:1],
        )
    if reason == "lost":
        r = replace(r, attempts=r.attempts[:1])
    if reason == "duplicated":
        r = replace(r, attempts=(*r.attempts, replace(r.attempts[-1], number=2)))
    if reason == "changed_control":
        r = replace(r, controls="e" * 64)
    e = execution(r)
    if reason == "not_finished":
        e = replace(e, cause="cancelled", status=130)
    if reason == "foreign":
        e = replace(e, gap="check_working_import")
    if reason == "clock":
        e = replace(e, gap="check_clock")
    if reason == "nonzero":
        e = replace(e, code=1, status=1)
    result = book.finish(book.begin(SNAP), e)
    assert not result.approved_pass and not book.latest().approved_pass


def test_exit_only_and_immutable_finish(tmp_path: Path) -> None:
    book = recorder(tmp_path)
    argv = (sys.executable, "-c", "pass")
    book.approve(argv, SNAP, None, timeout=60, expires=EXPIRES)
    start = book.begin(SNAP)
    assert start.approval.argv == argv
    e = replace(execution(report("passed")), report=None)
    accepted = book.finish(start, e)
    assert accepted == book.finish(start, e) == book.latest()
    assert accepted.outcome is None and not accepted.approved_pass
    with pytest.raises(HarnessError):
        book.finish(start, replace(e, status=1, code=1))


def test_contested_start_reselects_before_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    book = recorder(tmp_path)
    approve(book)
    first = recorder(tmp_path)
    append = book.store.append
    count = 0

    def alongside(*args: Any, **kwargs: Any) -> d.Receipt:
        nonlocal count
        count += 1
        if count == 1:
            first.begin(SNAP)
        return append(*args, **kwargs)

    monkeypatch.setattr(book.store, "append", alongside)
    start = book.begin(SNAP)
    assert count == 2 and start.pin.revision == 2


def test_lost_finish_acknowledgement_is_not_a_second_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    book = recorder(tmp_path)
    approve(book)
    started = book.begin(SNAP)
    append = book.store.append
    ids: list[str] = []

    def interrupted(event: d.Event, **kwargs: Any) -> d.Receipt:
        ids.append(event.event_id)
        receipt = append(event, **kwargs)
        if len(ids) == 1:
            raise HarnessError("state_lock_busy")
        return receipt

    monkeypatch.setattr(book.store, "append", interrupted)
    reading = book.finish(started, execution(report("passed", "passed")))
    assert reading.approved_pass and len(set(ids)) == 1 and reading == book.latest()


@pytest.mark.parametrize(
    "reason", ["unobserved", "cleanup", "expired", "build", "foreign", "clock"]
)
def test_failure_at_publication(tmp_path: Path, reason: str) -> None:
    book = recorder(tmp_path)
    approve(book)
    started = book.begin(SNAP)
    e = execution(report("passed", "passed"))
    assert e.report is not None
    if reason == "unobserved":
        e = replace(e, report=replace(e.report, copied=0))
    if reason == "cleanup":
        e = replace(e, cleaned=False)
        saved = book.finish(started, e)
        assert saved.approved_pass and not saved.result.cleanup
        assert book.latest() == saved
        return
    if reason == "expired":
        book.store.clock.set(100 * 10**9)
        with pytest.raises(HarnessError):
            book.finish(started, e)
        return
    if reason == "build":
        e = replace(e, runtime="7" * 64)
    if reason == "foreign":
        assert e.report is not None
        e = replace(e, report=replace(e.report, working=1))
    if reason == "clock":
        e = replace(e, finished=clock.utc_stamp(1))
    assert not book.finish(started, e).approved_pass


def test_no_shared_latest_across_worktrees(tmp_path: Path) -> None:
    from harness_evidence.receipts import Recorder

    b = recorder(tmp_path)
    approve(b)
    other = Recorder(b.store, "c" * 64, "a" * 64, "e" * 64, "f" * 64)
    assert other.latest() is None
    b.finish(b.begin(SNAP), execution(report("passed", "passed")))
    other.finish(other.begin(SNAP), execution(report("passed", "failed")))
    latest = other.latest()
    assert latest is not None and b.latest().approved_pass and not latest.approved_pass
    foreign = Recorder(b.store, "4" * 64, "a" * 64, "e" * 64, "f" * 64)
    with pytest.raises(HarnessError, match="project_unapproved"):
        foreign.begin(SNAP)


def test_scoped_skip_and_expiry(tmp_path: Path) -> None:
    b = recorder(tmp_path)
    plan = replace(report("passed", "passed"), attempts=())
    limit = clock.utc_stamp(50 * 10**9)
    b.approve(
        ARGV,
        SNAP,
        plan,
        timeout=60,
        expires=EXPIRES,
        exceptions=(("example_1", "example_0", "alternate", limit),),
    )
    observed = b.finish(b.begin(SNAP), execution(report("passed", "skipped")))
    assert observed.outcome.verdict == "allow" and not observed.approved_pass
    assert observed.successful and not observed.accepted
    assert b.latest().outcome.waived
    b.store.clock.set(50 * 10**9)
    assert b.latest().outcome == observed.outcome
    b.store.clock.set(100 * 10**9)
    assert b.latest().dated and b.latest().outcome == observed.outcome


@pytest.mark.parametrize(
    ("actual", "reason", "positive"),
    [
        ("skipped", None, False),
        ("passed", None, True),
        ("failed", "failed", False),
        ("xpass", "xpass", False),
    ],
)
def test_use_an_optional_exception_only_for_a_skip(
    tmp_path: Path, actual: str, reason: str | None, positive: bool
) -> None:
    book = recorder(tmp_path)
    plan = replace(report("passed", "passed"), attempts=())
    approval = book.approve(
        ARGV,
        SNAP,
        plan,
        timeout=60,
        expires=EXPIRES,
        exceptions=(
            ("example_1", "example_0", "alternate", clock.utc_stamp(50 * 10**9)),
        ),
    )
    signed = approval.plan.inventory
    saved = book.finish(book.begin(SNAP), execution(report("passed", actual)))
    assert saved.outcome.reason == reason
    assert saved.approved_pass == positive
    assert saved.successful == (actual in ("passed", "skipped"))
    assert saved.result.approved_inventory == signed == book.previous().inventory
    assert bool(saved.outcome.waivers) == (actual == "skipped")
    assert book.latest() == saved


def test_expected_failures_are_stable_after_approval_expiry(tmp_path: Path) -> None:
    b = recorder(tmp_path)
    plan = replace(report("passed", "xfail"), attempts=(), xfails=("example_1",))
    b.approve(ARGV, SNAP, plan, timeout=60, expires=EXPIRES)
    saved = b.finish(b.begin(SNAP), execution(report("passed", "xfail")))
    assert len(saved.outcome.xfailed) == 1 and not saved.approved_pass
    b.store.clock.set(100 * 10**9)
    assert b.latest().outcome == saved.outcome and b.latest().dated


def test_new_skip_after_an_exception_ends_is_required(tmp_path: Path) -> None:
    b = recorder(tmp_path)
    plan = replace(report("passed", "passed"), attempts=())
    limit = clock.utc_stamp(50 * 10**9)
    b.approve(
        ARGV,
        SNAP,
        plan,
        timeout=60,
        expires=EXPIRES,
        exceptions=(("example_1", "example_0", "ok", limit),),
    )
    for moment, reason in [(49, None), (50, "mixed-skip"), (51, "mixed-skip")]:
        b.store.clock.set(moment * 10**9)
        stamp = clock.utc_stamp(moment * 10**9)
        e = replace(
            execution(report("passed", "skipped")), started=stamp, finished=stamp
        )
        reading = b.finish(b.begin(SNAP), e)
        assert reading.outcome.reason == reason
        assert reading.successful == (moment < 50)
        if moment >= 50:
            assert len(reading.outcome.required) == 2
            assert not reading.outcome.waivers
        assert b.latest() == reading
