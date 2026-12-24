"""A signal is only noted, and ends a run between two steps or while it waits."""

import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Generator
from pathlib import Path

import pytest

from harness_core.stopping import SIGNALS, Stopping, listening


@pytest.fixture(autouse=True)
def _as_a_person_starts_it() -> Generator[None]:
    """A script that runs the tests beside something else makes them ignore Ctrl-C, and `listening` respects that."""
    before = {one: signal.signal(one, signal.default_int_handler) for one in SIGNALS}
    yield
    for one, handler in before.items():
        signal.signal(one, handler)


def _soon(act: Callable[[], object]) -> None:
    threading.Timer(0.3, act).start()


def _python(code: str) -> list[str]:
    return [sys.executable, "-c", code]


@pytest.mark.parametrize("sign", SIGNALS)
def test_a_signal_is_noted_and_strikes_nothing(sign: signal.Signals) -> None:
    before = {one: signal.getsignal(one) for one in SIGNALS}
    with listening() as stopping:
        stopping.look()
        for _ in range(3):
            signal.raise_signal(sign)
        assert stopping.asked
        with pytest.raises(KeyboardInterrupt):
            stopping.look()
    assert {one: signal.getsignal(one) for one in SIGNALS} == before


def test_a_signal_that_was_to_be_ignored_stays_ignored() -> None:
    before = signal.signal(signal.SIGHUP, signal.SIG_IGN)
    try:
        with listening() as stopping:
            signal.raise_signal(signal.SIGHUP)
            assert not stopping.asked
        assert signal.getsignal(signal.SIGHUP) == signal.SIG_IGN
    finally:
        signal.signal(signal.SIGHUP, before)


def test_what_is_waited_for_comes_back_with_its_own_error() -> None:
    def fails() -> None:
        raise TimeoutError("its own")

    assert Stopping().wait_for(lambda: "here") == "here"
    with pytest.raises(TimeoutError, match="its own"):
        Stopping().wait_for(fails)


def test_nobody_waits_any_longer_for_what_hangs() -> None:
    hangs = threading.Event()
    with listening() as stopping:
        _soon(lambda: os.kill(os.getpid(), signal.SIGTERM))
        began = time.monotonic()
        with pytest.raises(KeyboardInterrupt):
            stopping.wait_for(lambda: hangs.wait(30))
    assert time.monotonic() - began < 5
    hangs.set()
    done: list[int] = []
    with pytest.raises(KeyboardInterrupt):
        stopping.wait_for(lambda: done.append(1))
    assert not done


def test_work_that_ended_because_of_the_note_has_no_result() -> None:
    with listening() as stopping:

        def work() -> str:
            os.kill(os.getpid(), signal.SIGTERM)
            while not stopping.asked:
                time.sleep(0.001)
            return "a part"

        with pytest.raises(KeyboardInterrupt):
            stopping.wait_for(work)


def test_a_program_is_read_to_its_end_however_long_it_talks() -> None:
    slow = "import sys, time\nfor _ in range(4): print('x' * 90_000, flush=True); time.sleep(0.15)"
    done = Stopping().run(
        _python(f"{slow}\nprint('no', file=sys.stderr); sys.exit(4)"),
        timeout=60,
        env=None,
    )
    assert (len(done.stdout), done.stderr, done.returncode) == (360_004, "no\n", 4)


@pytest.mark.parametrize("asked", [True, False])
def test_a_program_that_is_not_waited_for_has_ended(
    tmp_path: Path, asked: bool
) -> None:
    code = f"import os, time; open({str(tmp_path / 'pid')!r}, 'w').write(str(os.getpid())); time.sleep(60)"
    with listening() as stopping:
        if asked:
            _soon(lambda: os.kill(os.getpid(), signal.SIGINT))
        with pytest.raises(KeyboardInterrupt if asked else subprocess.TimeoutExpired):
            stopping.run(_python(code), timeout=30 if asked else 1.5, env=None)
    with pytest.raises(ProcessLookupError):
        os.kill(int((tmp_path / "pid").read_text()), 0)


def test_no_program_starts_after_the_signal(tmp_path: Path) -> None:
    stopping = Stopping()
    stopping.asked = True
    with pytest.raises(KeyboardInterrupt):
        stopping.run(
            _python(f"open({str(tmp_path / 'x')!r}, 'w')"), timeout=9, env=None
        )
    assert not list(tmp_path.iterdir())
