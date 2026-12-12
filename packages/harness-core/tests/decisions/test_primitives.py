"""Shared file primitives on real descriptors. No session data in a decision stream."""

import fcntl
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from harness_core import files, journal, paths
from harness_core.errors import HarnessError


def test_decision_source(tmp_path: Path) -> None:
    root = tmp_path / "decisions"
    journal.JournalWriter(root).append(
        session="acme", kind="system", provider="harness", source="decision", text="{}"
    )
    assert [entry.source for entry in journal.read_since(root, "acme").entries] == [
        "decision"
    ]
    assert not journal.read_since(tmp_path / "journal", "acme").entries


@pytest.mark.parametrize("override", [False, True])
def test_separate_roots(tmp_path: Path, override: bool) -> None:
    p = paths.resolve(
        {"HOME": str(tmp_path)},
        state_dir=str(tmp_path / "elsewhere") if override else None,
    )
    assert p.decisions_dir == p.state / "decisions"
    assert p.skills_dir == p.state / "skills"
    assert p.journal_dir not in p.decisions_dir.parents
    assert p.journal_dir not in p.skills_dir.parents


def test_concurrent_readers_exclude_writer(tmp_path: Path, fs_type: str) -> None:
    lock = tmp_path / "lock"
    entered, leave, written = threading.Event(), threading.Event(), threading.Event()

    def reader() -> None:
        with files.shared_lock(lock, timeout_s=1):
            entered.set()
            assert leave.wait(5)

    def writer() -> None:
        with files.exclusive_lock(lock, timeout_s=3):
            written.set()

    with ThreadPoolExecutor(2) as pool:
        try:
            with files.shared_lock(lock):
                r = pool.submit(reader)
                assert entered.wait(2)
                w = pool.submit(writer)
                assert not written.wait(0.1)
            assert not written.wait(0.1)
        finally:
            leave.set()
        r.result(5)
        w.result(5)
        assert written.is_set()


@pytest.mark.parametrize("first", ["read", "write"])
@pytest.mark.parametrize("next_mode", ["read", "write"])
def test_no_lock_upgrade_or_reentry(tmp_path: Path, first: str, next_mode: str) -> None:
    locks = {"read": files.shared_lock, "write": files.exclusive_lock}
    with locks[first](tmp_path / "lock"):
        with (
            pytest.raises(HarnessError) as error,
            locks[next_mode](tmp_path / "lock", timeout_s=0),
        ):
            pytest.fail("nested lock")
        assert error.value.code == "state_lock_reentrant"


@pytest.mark.parametrize("shared_turnstile", [True, False], ids=["mutation", "correct"])
def test_overlapping_readers_cannot_starve_writer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    shared_turnstile: bool,
    fs_type: str,
) -> None:
    """Stretch the interval after entering the turnstile. Only its mode changes.

    A deliberate baton pass gives an arriving reader a chance to enter before
    its predecessor attempts the main lock. Under SH there is always a holder
    at the turnstile. EX forces the predecessor to move on alone.
    """
    lock = tmp_path / "lock"
    turn = tmp_path / "lock.turn"
    with files.exclusive_lock(lock):
        turn_inode = turn.stat().st_ino
    real = fcntl.flock
    baton = threading.Condition()
    stopped = threading.Event()
    entered = blocked = 0
    readers = threading.local()

    def widened(fd: int, operation: int) -> None:
        nonlocal entered, blocked
        is_turn = (
            getattr(readers, "active", False)
            and os.fstat(fd).st_ino == turn_inode
            and operation != fcntl.LOCK_UN
        )
        if is_turn and shared_turnstile:
            operation = (operation & ~fcntl.LOCK_EX) | fcntl.LOCK_SH
        try:
            real(fd, operation)
        except BlockingIOError:
            if is_turn:
                with baton:
                    blocked += 1
                    baton.notify_all()
            raise
        if is_turn:
            with baton:
                entered += 1
                current = entered, blocked
                baton.notify_all()
                # Wait for an actual follower. It either joined the turnstile
                # or could not join it. A scheduling pause cannot end the handoff.
                assert baton.wait_for(
                    lambda: (entered, blocked) != current or stopped.is_set(), timeout=4
                )

    def read_continuously() -> None:
        readers.active = True
        while not stopped.is_set():
            with files.shared_lock(lock, timeout_s=5):
                time.sleep(0.002)

    monkeypatch.setattr(fcntl, "flock", widened)
    with ThreadPoolExecutor(6) as pool:
        jobs = [pool.submit(read_continuously) for _ in range(6)]
        try:
            with baton:
                assert baton.wait_for(lambda: entered >= 3, 3)
            started = time.monotonic()
            try:
                with files.exclusive_lock(lock, timeout_s=2):
                    acquired = True
            except HarnessError as exc:
                assert exc.code == "state_lock_busy"
                acquired = False
            elapsed = time.monotonic() - started
        finally:
            stopped.set()
            with baton:
                baton.notify_all()
            for job in jobs:
                job.result(6)
    print(
        f"shared_turnstile={shared_turnstile} entries={entered} acquired={acquired} wait_s={elapsed:.3f}"
    )
    if shared_turnstile:
        assert not acquired
    else:
        assert acquired and elapsed < 2


def test_writer_progress_without_instrumentation(tmp_path: Path) -> None:
    lock = tmp_path / "lock"
    stop = threading.Event()
    barrier = threading.Barrier(5)

    def read() -> None:
        with files.shared_lock(lock):
            barrier.wait(timeout=5)
        while not stop.is_set():
            with files.shared_lock(lock):
                time.sleep(0.003)

    with ThreadPoolExecutor(4) as pool:
        workers = [pool.submit(read) for _ in range(4)]
        try:
            barrier.wait(timeout=5)
            with files.exclusive_lock(lock, timeout_s=2):
                pass
        finally:
            stop.set()
            for worker in workers:
                worker.result(6)
