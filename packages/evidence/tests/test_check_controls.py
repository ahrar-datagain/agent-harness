"""Regression probes for platform observations and independent judgments."""

import ctypes
import sys
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest

from harness_evidence import run

from .test_receipts import SNAP, approve, execution, recorder, report


@pytest.mark.parametrize("error", [0, 5])
def test_darwin_group_empty_or_error(error: int) -> None:
    class Listing:
        def __call__(self, group: int, data: object, size: int) -> int:
            ctypes.set_errno(error)
            return 0

    class Library:
        proc_listpgrppids = Listing()

    group = getattr(run, "_mac_group")
    with patch.object(ctypes, "CDLL", return_value=Library()):
        if error:
            with pytest.raises(OSError):
                group(12345)
        else:
            assert group(12345) == set()


def test_edited_gate_never_receives_an_allow(tmp_path: Path) -> None:
    book = recorder(tmp_path)
    approve(book)
    changed = report("passed", "passed", controls="f" * 64)
    answer = book.finish(book.begin(SNAP), execution(changed))
    assert answer.outcome.verdict == "hold"
    assert book.latest().outcome.verdict == "hold"


def test_parent_checks_reported_process_exit(tmp_path: Path) -> None:
    (tmp_path / "test_demo.py").write_text("def test_one(): pass\n")
    with patch.object(
        run.events, "read", return_value=replace(report("passed"), exit=1)
    ):
        outcome = run.run_suite(
            (sys.executable, "-m", "pytest", "-q"), tmp_path, timeout=15
        )
    assert outcome.code == 0 and outcome.gap == "check_exit"


def test_only_expiry_can_surface_a_previous_finished_check(tmp_path: Path) -> None:
    book = recorder(tmp_path)
    approve(book)
    completed = book.begin(SNAP)
    book.current(completed)
    observed = book.finish(completed, execution(report("passed", "passed")))
    older = book.begin(SNAP)
    book.current(older)
    newest = book.begin(SNAP)
    book.current(newest)
    assert book.latest().unfinished and book.latest().result is None
    book.store.clock.set(100 * 10**9)
    dated = book.latest()
    assert dated.dated and dated.unfinished and dated.previous_finish
    assert dated.result == observed.result and not dated.accepted
    assert dated.outcome is None and dated.digest == observed.digest


@pytest.mark.parametrize("operation", ["remember", "forget"])
def test_optional_history_reference_does_not_change_authority_or_saving(
    tmp_path: Path, operation: str
) -> None:
    book = recorder(tmp_path)
    approve(book)
    evidence = execution(report("passed", "passed"))
    book.finish(book.begin(SNAP), evidence)
    start = book.begin(SNAP)
    with patch.object(book.archives, operation, side_effect=OSError):
        book.current(start)
        receipt = book.finish(start, evidence)
    assert receipt == book.latest() and receipt.approved_pass
    assert book.archives.recovery_warning


@pytest.mark.parametrize(
    "args",
    [["-n", "0"], ["-n0"], ["-n=0"], ["--numprocesses=0"], ["--numprocesses", "0"]],
)
def test_zero_workers_do_not_split_the_run(
    args: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_evidence.pytest_events import pytest_load_initial_conftests

    with open("/dev/null", "wb") as stream:
        monkeypatch.setenv("HARNESS_EVENTS_FD", str(stream.fileno()))
        monkeypatch.setenv("HARNESS_EVENTS_NONCE", "example")
        original = list(args)
        pytest_load_initial_conftests(args)
        assert args == original
