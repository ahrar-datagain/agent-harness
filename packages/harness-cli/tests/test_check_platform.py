"""Exercise the actual CLI on both workflow operating systems."""

import os
import signal
import subprocess
import sys
from contextlib import suppress
from typing import Any
from unittest.mock import patch

import pytest

from harness_cli import main

from .test_check import approval, command
from .test_leak_cli import Repo
from .test_project_resolution import checkout as checkout


def test_off_mid_run_cannot_publish(
    checkout: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    from harness_evidence import run

    checkout.add("measure.py", "pass\n")
    assert command(checkout, "python measure.py") == 0
    original = run.run_suite
    with patch.object(run, "run_suite", wraps=original) as invoking:

        def after(*args: Any, **kwargs: Any) -> run.Execution:
            result = original(*args, **kwargs)
            main(["project", "off"])
            return result

        invoking.side_effect = after
        assert main(["check"]) == 3
    out = capsys.readouterr().out
    assert "Result not saved." in out
    assert "Recorded " not in out
    assert main(["check"]) != 0


def test_both_real_processes_leave_one_latest_result(
    checkout: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    checkout.add("measure.py", "import time\ntime.sleep(0.1)\n")
    assert command(checkout, "python measure.py") == 0
    procs: list[subprocess.Popen[bytes]] = []
    try:
        for _ in range(2):
            procs.append(
                subprocess.Popen(
                    [sys.executable, "-m", "harness_cli", "check"],
                    cwd=checkout.root,
                    env=checkout.env,
                    start_new_session=True,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
            )
        for child in procs:
            out, err = child.communicate(timeout=25)
            assert (
                child.returncode == 0
                and b"Exit 0. Test count unknown." in out
                and not err
            )
    finally:
        for child in procs:
            if child.returncode is None:
                with suppress(ProcessLookupError):
                    os.killpg(child.pid, signal.SIGKILL)
                child.wait(timeout=4)
    capsys.readouterr()
    assert main(["status"]) == 0
    assert capsys.readouterr().out.count("Exit 0. Test count unknown.") == 1


def test_no_overclaim_on_unconfirmed_clock(
    checkout: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    approval(checkout)
    capsys.readouterr()
    with patch("harness_evidence.run._continuous", side_effect=OSError):
        assert main(["check"]) == 3
    out = capsys.readouterr().out
    assert "timing" in out.lower() and "2 of 2 passed" not in out


@pytest.mark.parametrize("spawn", [False, True])
def test_actual_session_cleanup(checkout: Repo, spawn: bool) -> None:
    from harness_evidence.run import run_suite

    # Runs on the native Mac workflow as well as Linux. The sleeper inherits
    # the leader's group. An orphan is also adopted on a Linux subreaper.
    child = "import subprocess,sys;subprocess.Popen([sys.executable,'-c','import time;time.sleep(20)'])"
    observed = run_suite(
        (sys.executable, "-c", child if spawn else "pass"), checkout.root, timeout=10
    )
    assert observed.code == 0 and observed.cleaned
    assert observed.left_count == int(spawn)
    assert observed.remaining == 0


def test_unavailable_group_listing_preserves_observed_tests(
    checkout: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    approval(checkout)
    capsys.readouterr()
    with patch("harness_evidence.run._members", side_effect=OSError):
        assert main(["check"]) == 0
    assert main(["status"]) == 0
    out = capsys.readouterr().out
    assert out.count("2 of 2 passed.") == 2
    assert out.count("Clean-up could not be verified.") == 2


def terminal_command(checkout: Repo, *args: str) -> tuple[int, bytes]:
    import errno
    import select
    import time

    master, slave = os.openpty()
    proc = None
    data = bytearray()
    try:
        proc = subprocess.Popen(
            [sys.executable, "-m", "harness_cli", *args],
            env=checkout.env,
            cwd=checkout.root,
            stdin=slave,
            stdout=slave,
            stderr=slave,
            start_new_session=True,
        )
        os.close(slave)
        slave = -1
        os.write(master, b"y\n" * 8)
        end = time.monotonic() + 45
        while True:
            left = end - time.monotonic()
            assert left > 0 and select.select([master], [], [], left)[0]
            try:
                block = os.read(master, 65536)
            except OSError as exc:
                if exc.errno == errno.EIO:
                    break
                raise
            if not block:
                break
            data.extend(block)
        return proc.wait(timeout=5), bytes(data)
    finally:
        if proc and proc.poll() is None:
            with suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=5)
        if slave >= 0:
            os.close(slave)
        os.close(master)


def test_person_can_approve_in_a_real_terminal(checkout: Repo) -> None:
    from .test_project_resolution import configure

    checkout.add("test_demo.py", "def test_ready(): pass\n")
    configure(checkout)
    rc, data = terminal_command(checkout, "check", "approve")
    assert rc == 0 and b"Approved locally." in data
    assert b"Collect now?" in data and b"1 test found." in data
    _, out = checkout.call([sys.executable, "-m", "harness_cli", "check"])
    assert "1 of 1 passed." in out


@pytest.mark.parametrize("collect", [True, False])
def test_observer_uses_supported_ini_access(checkout: Repo, collect: bool) -> None:
    from harness_evidence.run import run_suite

    # pytest_sessionstart runs outside some of the per-test warning contexts.
    # Set the filter in configure, before the observer starts taking readings.
    (checkout.root / "pytest.ini").write_text(
        "[pytest]\naddopts = -ra\ntestpaths = tests\nxfail_strict = true\n"
    )
    (checkout.root / "tests").mkdir()
    (checkout.root / "tests" / "test_example.py").write_text("def test_one(): pass\n")
    (checkout.root / "conftest.py").write_text(
        "import warnings\n"
        "def pytest_configure(config):\n"
        "    warnings.filterwarnings('error', module=r'^_local_check_')\n"
    )
    observed = run_suite(
        (sys.executable, "-m", "pytest", "-q"),
        checkout.root,
        timeout=30,
        collect=collect,
    )
    assert observed.code == 0 and observed.gap is None
    assert observed.report and len(observed.report.selected) == 1
    assert len(observed.report.attempts) == (0 if collect else 1)
