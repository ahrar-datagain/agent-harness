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


@pytest.mark.skipif(
    sys.platform != "darwin", reason="Requires the native libproc group listing"
)
@pytest.mark.parametrize("sleeper", [False, True])
def test_native_group_before_and_after_wait(
    sleeper: bool, capsys: pytest.CaptureFixture[str]
) -> None:
    """Compare the real kernel readings while the parent still owns the leader."""
    import os
    import select
    import signal
    import subprocess
    import time
    from contextlib import suppress

    listing = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True).proc_listpgrppids
    listing.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_int]
    listing.restype = ctypes.c_int
    group = getattr(run, "_mac_group")
    code = """import os,subprocess,sys,signal
signal.alarm(15)
other=0
if sys.argv[1]=='yes':
    other=subprocess.Popen([sys.executable,'-c','import time;time.sleep(15)'],stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL).pid
print(other,flush=True)
sys.stdin.buffer.read(1)
os._exit(0)
"""
    leader = subprocess.Popen(
        [sys.executable, "-c", code, "yes" if sleeper else "no"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    other = 0

    def read(stage: str) -> set[int] | None:
        ctypes.set_errno(0)
        size = listing(leader.pid, None, 0)
        sizing_error = ctypes.get_errno()
        # The fixture owns exactly one or two processes. Also query with
        # storage when sizing reports zero, so both modes are observable.
        pids = (ctypes.c_int * max(3, size + 1))()
        ctypes.set_errno(0)
        count = listing(leader.pid, pids, ctypes.sizeof(pids))
        error = ctypes.get_errno()
        found = set(pids[: max(0, count)])
        try:
            actual: set[int] | None = group(leader.pid)
        except OSError:
            actual = None
        with capsys.disabled():
            print(
                "native group",
                stage,
                "sleeper",
                sleeper,
                "size/errno",
                size,
                sizing_error,
                "count/errno",
                count,
                error,
                "leader",
                leader.pid in found,
                "member",
                bool(other and other in found),
                "reader",
                len(actual) if actual is not None else "unavailable",
                flush=True,
            )
        return actual

    assert leader.stdin and leader.stdout
    try:
        assert select.select([leader.stdout], [], [], 5)[0]
        other = int(leader.stdout.readline())
        live = read("live")
        # A kernel exit notification does not consume wait status. The
        # leader's PID cannot be reused until we reap it ourselves.
        queue = getattr(select, "kqueue")
        event = getattr(select, "kevent")
        events = queue()
        notified = False
        try:
            on_exit = event(
                leader.pid,
                filter=getattr(select, "KQ_FILTER_PROC"),
                flags=getattr(select, "KQ_EV_ADD") | getattr(select, "KQ_EV_ONESHOT"),
                fflags=getattr(select, "KQ_NOTE_EXIT"),
            )
            events.control([on_exit], 0, 1)
            leader.stdin.close()
            notified = bool(events.control(None, 1, 5))
        finally:
            events.close()
        # Prefer the same non-consuming indication used by the supervisor
        # when this build exposes waitid. A kqueue notification can arrive
        # slightly before a wait status becomes available.
        waitable = None
        if hasattr(os, "waitid"):
            until = time.monotonic() + 3
            while time.monotonic() < until:
                waitable = (
                    os.waitid(
                        os.P_PID, leader.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT
                    )
                    is not None
                )
                if waitable:
                    break
                time.sleep(0.01)
        with capsys.disabled():
            print(
                "native group notification", notified, "waitable", waitable, flush=True
            )
        exited = read("exited-unreaped")
        try:
            os.killpg(leader.pid, signal.SIGKILL)
            result = 0
        except OSError as exc:
            result = exc.errno
        with capsys.disabled():
            print(
                "native group signal errno",
                result,
                "waitid",
                hasattr(os, "waitid"),
                flush=True,
            )
        exit_code = leader.wait(timeout=5)
        with capsys.disabled():
            print("native group leader status", exit_code, flush=True)
        until = time.monotonic() + 3
        while sleeper and time.monotonic() < until:
            try:
                if not group(leader.pid):
                    break
            except OSError:
                break
            time.sleep(0.02)
        empty = read("after-wait")
        expected = {leader.pid, other} if sleeper else {leader.pid}
        assert notified and waitable is not False and exit_code == 0
        assert live == expected
        assert exited == expected
        assert empty == set()
    finally:
        if leader.returncode is None:
            with suppress(ProcessLookupError):
                os.killpg(leader.pid, signal.SIGKILL)
            leader.wait(timeout=5)
        leader.stdin.close()
        leader.stdout.close()


@pytest.mark.parametrize("case", ["exited", "live", "unknown", "timeout"])
def test_group_signal_requires_a_possible_live_target(case: str) -> None:
    """Replay the native readings while a real group leader has wait status."""
    import errno
    import os
    import time
    from unittest.mock import patch

    calls = 0

    def members(pid: int) -> set[int]:
        nonlocal calls
        calls += 1
        if case == "unknown":
            raise OSError
        if calls == 1:
            return {pid, pid + 1} if case == "live" else {pid}
        return set()

    original = os.killpg

    def signal_group(pid: int, sig: int) -> None:
        if case == "timeout":
            original(pid, sig)
        else:
            raise PermissionError(errno.EPERM, "group")

    from tempfile import TemporaryDirectory

    with (
        TemporaryDirectory() as work,
        patch.object(sys, "platform", "darwin"),
        patch.object(run, "_continuous", side_effect=time.monotonic),
        patch.object(run, "_mac_group", side_effect=members),
        patch.object(os, "killpg", side_effect=signal_group) as sent,
    ):
        waiting = case == "timeout"
        result = run.run_suite(
            (sys.executable, "-c", "import time;time.sleep(3)" if waiting else "pass"),
            Path(work),
            timeout=0.25 if waiting else 10,
        )
    if case == "exited":
        assert result.cleaned and not result.remaining and result.code == 0
        sent.assert_not_called()
    elif case == "timeout":
        assert result.status == 124 and sent.call_count == 1
    else:
        assert not result.cleaned and sent.call_count == 1


def test_expiry_before_the_final_check_still_recovers_the_prior_finish(
    tmp_path: Path,
) -> None:
    from harness_core.errors import HarnessError

    book = recorder(tmp_path)
    approve(book)
    first = book.begin(SNAP)
    book.current(first)
    finished = book.finish(first, execution(report("passed", "passed")))
    second = book.begin(SNAP)
    book.store.clock.set(100 * 10**9)
    with pytest.raises(HarnessError, match="project_unapproved"):
        book.current(second)
    dated = book.latest()
    assert dated.dated and dated.unfinished and dated.previous_finish
    assert dated.result == finished.result and not dated.accepted


def test_inactive_monitor_cannot_certify_even_a_matching_pair(tmp_path: Path) -> None:
    book = recorder(tmp_path)
    approve(book)
    observed = report("passed", "passed")
    test = replace(observed.attempts[0], active=False)
    assert test.starts == test.returns == 1
    reading = book.finish(
        book.begin(SNAP),
        execution(replace(observed, attempts=(test, observed.attempts[1]))),
    )
    assert not reading.accepted
    assert reading.result.gap == "check_unreturned"
    assert book.latest() == reading


def test_only_start_registration_removed_before_observed_return(tmp_path: Path) -> None:
    (tmp_path / "test_example.py").write_text("""import sys
def test_one():
    m=sys.monitoring
    for tool in range(6):
        if m.get_tool(tool) and m.get_local_events(tool,test_one.__code__) & m.events.PY_START:
            m.set_local_events(tool,test_one.__code__,m.events.PY_RETURN)
""")
    observed = run.run_suite(
        (sys.executable, "-m", "pytest", "-q"), tmp_path, timeout=20
    )
    assert observed.report and observed.code == 0
    (attempt,) = observed.report.attempts
    assert attempt.starts == attempt.returns == 1 and not attempt.active
