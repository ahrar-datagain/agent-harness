"""Direct command results and command ownership on both supported platforms."""

import os
import signal
import sys
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from harness_core.errors import HarnessError


def observe(root: Path, code: str, **kwargs: Any) -> Any:
    argv = (sys.executable, "-c", code)
    from harness_evidence.run import run_suite

    return run_suite(argv, root, **kwargs)


@pytest.mark.parametrize("exit_code", [0, 1, 5, 124, 125, 126, 127, 130, 143])
def test_actual_command_exit(tmp_path: Path, exit_code: int) -> None:
    run = observe(tmp_path, f"raise SystemExit({exit_code})", timeout=8)
    assert (run.code, run.cause, run.report) == (exit_code, "exit", None)


def test_separate_clean_home_and_no_sensitive_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("EXAMPLE_PRIVATE_MARKER", "example")
    result = observe(
        tmp_path,
        "import os; assert 'EXAMPLE_PRIVATE_MARKER' not in os.environ; assert os.environ['HOME'] != os.getcwd()",
        timeout=8,
    )
    assert result.code == 0


def test_signal_is_not_shell_status(tmp_path: Path) -> None:
    result = observe(
        tmp_path, "import os,signal;os.kill(os.getpid(),signal.SIGTERM)", timeout=8
    )
    assert (
        result.code == -signal.SIGTERM
        and result.cause == "signal"
        and result.status == 143
    )


def test_deadline_and_descendants(tmp_path: Path) -> None:
    code = """import os,signal,time,subprocess,sys
child=subprocess.Popen([sys.executable,'-c','import time;time.sleep(20)'])
open('pid','w').write(str(child.pid))
signal.signal(signal.SIGTERM,signal.SIG_IGN)
time.sleep(20)
"""
    result = observe(tmp_path, code, timeout=1.5)
    assert result.cause == "timeout" and result.status == 124
    if sys.platform == "linux":
        assert result.cleaned
        if (tmp_path / "pid").exists():
            with pytest.raises(ProcessLookupError):
                os.kill(int((tmp_path / "pid").read_text()), 0)


def test_last_check_precedes_child(tmp_path: Path) -> None:
    @contextmanager
    def revoked() -> Generator[None]:
        raise HarnessError("project_changed")
        yield

    with pytest.raises(HarnessError, match="project_changed"):
        observe(tmp_path, "open('called','w')", timeout=5, before=revoked)
    assert not (tmp_path / "called").exists()


def test_cancel_reaps_group_and_restores_handler(tmp_path: Path) -> None:
    previous = signal.getsignal(signal.SIGINT)
    r = observe(
        tmp_path,
        "import signal,time,os;os.kill(os.getppid(),signal.SIGINT); time.sleep(20)",
        timeout=6,
    )
    assert (r.status, r.cause) == (130, "cancelled")
    assert signal.getsignal(signal.SIGINT) is previous


def test_unproved_clock_never_asserts_elapsed_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_evidence import run

    def missing() -> float:
        raise OSError

    monkeypatch.setattr(run, "_continuous", missing)
    r = observe(tmp_path, "pass", timeout=8)
    assert r.code == 0 and r.gap == "check_clock"


def test_agent_path_does_not_change_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_evidence.run import resolve, runtime

    argv = resolve((sys.executable, "-c", "pass"))
    initial = runtime(argv)
    monkeypatch.setenv("PATH", str(tmp_path))
    assert runtime(argv) == initial


def test_pinned_executable_missing(tmp_path: Path) -> None:
    from harness_evidence.run import resolve

    with pytest.raises(HarnessError, match="check_pinned_missing"):
        resolve((str(tmp_path / "gone"),))


def test_opt_in_variables_follow_the_launch_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_evidence.run import run_suite

    name = "EXAMPLE_MODE"
    argv = (
        sys.executable,
        "-c",
        "import os; assert os.environ.get('EXAMPLE_MODE')=='local' and 'EXAMPLE_OTHER' not in os.environ",
    )
    monkeypatch.setenv(name, "local")
    monkeypatch.setenv("EXAMPLE_OTHER", "private")
    assert run_suite(argv, tmp_path, timeout=8, passthrough=(name,)).code == 0
    monkeypatch.delenv(name)
    with pytest.raises(HarnessError, match="check_env_missing"):
        run_suite(argv, tmp_path, timeout=8, passthrough=(name,))
