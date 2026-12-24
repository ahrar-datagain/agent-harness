"""Private files: modes, refusals, atomic write under crash and contention, and the locked state file."""

import ctypes
import errno
import fcntl
import json
import os
import runpy
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Protocol
from unittest import mock

import pytest

from harness_core import clock, files
from harness_core.errors import HarnessError


class ProcsLike(Protocol):
    def start(
        self, *args: str, env: dict[str, str] | None = None
    ) -> subprocess.Popen[str]: ...

    def run_all(
        self, commands: Sequence[Sequence[str]], *, timeout: float = 120
    ) -> list[str]: ...


@contextmanager
def umask(value: int) -> Generator[None]:
    old = os.umask(value)
    try:
        yield
    finally:
        os.umask(old)


def mode(path: Path) -> int:
    return path.stat().st_mode & 0o777


def raises(code: str, action: Callable[[], object]) -> HarnessError:
    with pytest.raises(HarnessError) as caught:
        action()
    assert caught.value.code == code, str(caught.value)
    return caught.value


def wait_ready(proc: subprocess.Popen[str]) -> None:
    assert proc.stdout is not None
    assert proc.stdout.readline().strip() == "ready"


# --- private directories and files -------------------------------------------------------------------------------


def test_private_dirs_are_exactly_0700(tmp_path: Path) -> None:
    shared = tmp_path / "shared"
    shared.mkdir(mode=0o755)
    shared.chmod(0o755)
    for mask in (0o000, 0o077, 0o022):
        with umask(mask):
            base = shared / f"base-{mask:o}"
            made = files.ensure_private_dir(base / "a" / "b", base=base)
            assert made == base / "a" / "b"
            for directory in (base, base / "a", base / "a" / "b"):
                assert mode(directory) == 0o700
    assert mode(shared) == 0o755  # above the base: never changed
    missing_parent = tmp_path / "new-parent" / "deeper" / "base"
    with umask(0o000):
        files.ensure_private_dir(missing_parent)
    assert mode(tmp_path / "new-parent") == 0o700
    assert mode(tmp_path / "new-parent" / "deeper") == 0o700


def test_private_dirs_narrow_or_refuse(tmp_path: Path) -> None:
    wide = tmp_path / "wide"
    wide.mkdir()
    wide.chmod(0o775)
    files.ensure_private_dir(wide)
    assert mode(wide) == 0o700

    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    assert (
        raises("file_unsafe", lambda: files.ensure_private_dir(link)).detail["reason"]
        == "symlink"
    )

    plain = tmp_path / "plain"
    plain.write_text("x", encoding="utf-8")
    assert (
        raises("file_unsafe", lambda: files.ensure_private_dir(plain)).detail["reason"]
        == "not_dir"
    )

    read_only = tmp_path / "read-only"
    read_only.mkdir()
    read_only.chmod(0o500)
    try:
        if os.geteuid() != 0:
            raises(
                "file_permission_denied", lambda: files.ensure_private_dir(read_only)
            )
            assert mode(read_only) == 0o500  # never reopened
    finally:
        read_only.chmod(0o700)

    raises(
        "file_path_invalid",
        lambda: files.ensure_private_dir(tmp_path / "x", base=tmp_path / "y"),
    )


def test_private_append_file(tmp_path: Path) -> None:
    for mask in (0o000, 0o277):
        with umask(mask):
            target = tmp_path / f"append-{mask:o}"
            fd = files.open_private_append(target)
            try:
                os.write(fd, b"one\n")
            finally:
                os.close(fd)
            assert mode(target) == 0o600
    wide = tmp_path / "wide"
    wide.write_text("", encoding="utf-8")
    wide.chmod(0o664)
    os.close(files.open_private_append(wide))
    assert mode(wide) == 0o600

    link = tmp_path / "link"
    link.symlink_to(wide)
    assert (
        raises("file_unsafe", lambda: files.open_private_append(link)).detail["reason"]
        == "symlink"
    )
    hard = tmp_path / "hard"
    os.link(wide, hard)
    assert (
        raises("file_unsafe", lambda: files.open_private_append(hard)).detail["reason"]
        == "links"
    )
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo, 0o600)
    assert (
        raises("file_unsafe", lambda: files.open_private_append(fifo)).detail["reason"]
        == "not_regular"
    )
    raises(
        "file_not_found",
        lambda: files.open_private_append(tmp_path / "missing-dir" / "f"),
    )


# --- atomic write ----------------------------------------------------------------------------------------------


def test_atomic_write_keeps_the_mode_and_leaves_nothing(tmp_path: Path) -> None:
    target = tmp_path / "state.json"
    with umask(0o077):
        assert files.atomic_write(target, b"{}\n") is True
        assert mode(target) == 0o600
        files.atomic_write(target, b'{"a": 1}\n', mode=0o644)
        assert mode(target) == 0o644
    assert target.read_bytes() == b'{"a": 1}\n'
    assert sorted(p.name for p in tmp_path.iterdir()) == ["state.json"]
    once = tmp_path / "once"
    assert files.atomic_write(once, b"first", replace=False) is True
    assert files.atomic_write(once, b"second", replace=False) is False
    assert once.read_bytes() == b"first"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["once", "state.json"]
    raises("file_mode_invalid", lambda: files.atomic_write(target, b"", mode=0o4755))


def test_atomic_write_failure_removes_the_temp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "state.json"
    target.write_bytes(b"old\n")

    def no_space(fd: int, data: object) -> int:
        raise OSError(errno.ENOSPC, "No space left on device")

    with monkeypatch.context() as patch:
        patch.setattr(os, "write", no_space)
        error = raises("file_no_space", lambda: files.atomic_write(target, b"new\n"))
    assert error.detail["errno"] == "ENOSPC"

    def broken_sync(fd: int) -> None:
        raise OSError(errno.EIO, "I/O error")

    with monkeypatch.context() as patch:
        patch.setattr(files, "_sync", broken_sync)
        raises("file_io_error", lambda: files.atomic_write(target, b"new\n"))
    assert target.read_bytes() == b"old\n"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["state.json"]
    raises(
        "file_not_found", lambda: files.atomic_write(tmp_path / "missing" / "f", b"")
    )


def test_crash_between_temp_and_rename(
    tmp_path: Path, procs: ProcsLike, fs_type: str
) -> None:
    target = tmp_path / "state.json"
    target.write_bytes(b'{"old": true}\n')
    holder = procs.start("pause-before-rename", str(target))
    wait_ready(holder)  # the temp is written and fsynced; the rename has not happened
    holder.kill()
    holder.wait(timeout=30)
    assert target.read_bytes() == b'{"old": true}\n'
    temps = [p.name for p in tmp_path.iterdir() if p.name != "state.json"]
    assert (
        len(temps) == 1
        and temps[0].startswith(".state.json.")
        and temps[0].endswith(".tmp")
    )
    assert (tmp_path / temps[0]).read_bytes() == b'{"new": true}\n'
    assert files.sweep_stale_temps(tmp_path) == 0  # young: could be a live write
    later = clock.ManualClock(time.time_ns() + 2 * 3600 * 1_000_000_000)
    assert files.sweep_stale_temps(tmp_path, clock=later) == 1
    assert sorted(p.name for p in tmp_path.iterdir()) == ["state.json"]


def test_readers_see_whole_files_only(
    tmp_path: Path, procs: ProcsLike, fs_type: str
) -> None:
    """Calibrated: a plain in-place writer gives readers partial files; atomic_write never does."""
    results: dict[str, dict[str, int]] = {}
    for kind in ("plain", "atomic"):
        target = tmp_path / f"{kind}.json"
        files.atomic_write(target, b'{"i": -1}\n')
        reader = procs.start("read-loop", str(target), "4")
        procs.run_all([["replace-loop", str(target), "3000", kind]])
        out, _ = reader.communicate(timeout=60)
        results[kind] = json.loads(out)
    assert results["atomic"]["reads"] > 100
    assert results["atomic"]["bad"] == 0, results
    assert results["plain"]["bad"] > 0, results


# --- the lock and the locked state file --------------------------------------------------------------------------


def test_lock_busy_then_released_when_the_holder_dies(
    tmp_path: Path, procs: ProcsLike, fs_type: str
) -> None:
    lock = tmp_path / ".state.json.lock"
    holder = procs.start("hold-lock", str(lock))
    wait_ready(holder)
    started = time.monotonic()
    error = raises(
        "state_lock_busy", lambda: files.exclusive_lock(lock, timeout_s=0.2).__enter__()
    )
    waited = time.monotonic() - started
    assert 0.18 <= waited
    if os.environ.get("CI", "").lower() in ("true", "1"):
        assert waited < 1.0
    assert (
        isinstance(error.detail["waited_ms"], int) and error.detail["waited_ms"] >= 180
    )
    raises(
        "state_lock_busy", lambda: files.exclusive_lock(lock, timeout_s=0).__enter__()
    )
    acquired = threading.Event()

    def wait_without_limit() -> None:
        with files.exclusive_lock(lock, timeout_s=None):
            acquired.set()

    waiter = threading.Thread(target=wait_without_limit, daemon=True)
    waiter.start()
    assert not acquired.wait(0.3)  # no limit: still waiting while the holder lives
    holder.kill()
    holder.wait(timeout=30)
    assert acquired.wait(5)
    waiter.join(timeout=5)
    started = time.monotonic()
    with files.exclusive_lock(lock, timeout_s=5):
        assert time.monotonic() - started < 0.1
    assert lock.exists()  # the lock file is never removed


def test_ten_processes_never_lose_an_update(
    tmp_path: Path, procs: ProcsLike, fs_type: str
) -> None:
    """Calibrated: the same increments without the lock lose updates; with it, the count is exact."""
    unlocked = tmp_path / "unlocked.json"
    procs.run_all(
        [["state-increment", str(unlocked), "100", "unlocked"] for _ in range(10)]
    )
    lost = files.read_state(unlocked)
    assert isinstance(lost, dict) and isinstance(lost["n"], int) and lost["n"] < 1000

    locked = tmp_path / "locked.json"
    # The workers wait for the lock without a limit (a busy machine can make fsync slow); this bounds the run.
    procs.run_all(
        [["state-increment", str(locked), "100", "locked"] for _ in range(10)],
        timeout=600,
    )
    assert files.read_state(locked) == {"n": 1000}
    assert sorted(
        p.name
        for p in tmp_path.iterdir()
        if "locked.json" in p.name and "un" not in p.name
    ) == [
        ".locked.json.lock",
        ".locked.json.lock.turn",
        "locked.json",
    ]


def test_update_state_rules(tmp_path: Path) -> None:
    target = tmp_path / "onboard" / "state.json"
    files.ensure_private_dir(target.parent)

    def fail(value: files.JSON) -> files.JSON:
        raise RuntimeError("stop")

    with pytest.raises(RuntimeError):
        files.update_state(target, fail)
    assert not target.exists()

    assert files.update_state(target, lambda value: value) == {}
    assert not target.exists()  # unchanged default: nothing written

    def add(value: files.JSON) -> files.JSON:
        assert isinstance(value, dict)
        return {**value, "step": "done", "text": "café"}

    assert files.update_state(target, add) == {"step": "done", "text": "café"}
    assert mode(target) == 0o600
    assert (
        target.read_text(encoding="utf-8")
        == '{\n  "step": "done",\n  "text": "café"\n}\n'
    )
    before = target.stat()
    files.update_state(target, lambda value: value)
    after = target.stat()
    assert (before.st_ino, before.st_mtime_ns) == (
        after.st_ino,
        after.st_mtime_ns,
    )  # no write when unchanged

    (target.parent / ".state.json.locked.tmp").write_bytes(b"left by a dead holder")
    files.update_state(target, lambda value: {"step": "again"})
    assert files.read_state(target) == {"step": "again"}
    assert sorted(p.name for p in target.parent.iterdir()) == [
        ".state.json.lock",
        ".state.json.lock.turn",
        "state.json",
    ]

    raises(
        "state_value_invalid",
        lambda: files.update_state(target, lambda value: {"x": float("nan")}),
    )
    raises(
        "state_value_invalid",
        lambda: files.update_state(target, lambda value: {"x": "lone \ud800"}),
    )
    target.write_text("{not json", encoding="utf-8")
    error = raises("state_file_invalid", lambda: files.update_state(target, add))
    assert error.detail == {"reason": "json", "line": 1, "col": 2}
    assert (
        target.read_text(encoding="utf-8") == "{not json"
    )  # never reset to the default
    target.write_bytes(b"\xff\xfe")
    raises("state_file_invalid", lambda: files.read_state(target))

    assert files.read_state(tmp_path / "missing.json") == {}
    assert files.read_state(tmp_path / "missing.json", default=[1]) == [1]
    link = tmp_path / "link.json"
    link.symlink_to(target)
    assert (
        raises("file_unsafe", lambda: files.read_state(link)).detail["reason"]
        == "symlink"
    )


def test_read_state_below_a_base_follows_no_link_on_the_way(tmp_path: Path) -> None:
    """With ``base`` the file is reached through handles: a link below the base is refused, never followed."""
    base = tmp_path / "base"
    target = base / "one/two/state.json"
    target.parent.mkdir(parents=True)
    files.atomic_write(target, b'{"n": 1}')
    elsewhere = tmp_path / "elsewhere"
    (elsewhere / "two").mkdir(parents=True)
    files.atomic_write(elsewhere / "two/state.json", b'{"n": 2}')

    def read(path: Path = target, **more: object) -> object:
        return files.read_state(path, base=base, **more)  # type: ignore[arg-type]

    assert read() == {"n": 1}
    assert files.read_state(base / "state.json", base=base, default=[1]) == [1]
    assert read(base / "one/absent/state.json") == {}
    assert read(base / "absent/two/state.json", default=False) is False
    assert (
        files.read_state(tmp_path / "nowhere/x.json", base=tmp_path / "nowhere") == {}
    )
    with files.open_dir_below(target.parent, base=base) as folder:
        assert folder is not None and os.listdir(folder) == ["state.json"]
    with files.open_dir_below(base / "one/absent", base=base) as folder:
        assert folder is None
    outside = raises("file_path_invalid", lambda: read(elsewhere / "two/state.json"))
    assert outside.detail == {"reason": "outside_base"}

    # Without a base only the last name is protected, so the link is followed. With one it is refused.
    (base / "one").rename(base / "kept")
    (base / "one").symlink_to(elsewhere)
    assert files.read_state(target) == {"n": 2}
    assert raises("file_unsafe", read).detail == {"reason": "symlink"}
    (base / "one").unlink()
    (base / "one").write_text("a file")
    assert raises("file_unsafe", read).detail == {"reason": "not_dir"}
    (base / "one").unlink()
    (base / "kept").rename(base / "one")

    (base / "one/two").rename(base / "one/kept")
    (base / "one/two").symlink_to(base / "one/kept")
    assert raises("file_unsafe", read).detail == {"reason": "symlink"}
    (base / "one/two").unlink()
    (base / "one/kept").rename(base / "one/two")

    target.rename(base / "one/two/kept.json")
    target.symlink_to(base / "one/two/kept.json")
    assert raises("file_unsafe", read).detail == {"reason": "symlink"}
    target.unlink()
    (base / "one/two/kept.json").rename(target)
    assert read() == {"n": 1}

    # The base is the caller's anchor and is itself opened without following a link.
    alias = tmp_path / "alias"
    alias.symlink_to(base)
    linked = raises(
        "file_unsafe",
        lambda: files.read_state(alias / "one/two/state.json", base=alias),
    )
    assert linked.detail == {"reason": "symlink"}
    assert files.read_state(
        alias.resolve() / "one/two/state.json", base=alias.resolve()
    ) == {"n": 1}


# --- the turnstile ------------------------------------------------------------------------------------------------


def is_locked(path: Path) -> bool:
    """Whether another process holds a flock on ``path`` (tried without waiting from a fresh descriptor)."""
    fd = os.open(path, os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(fd)
    return False


def wait_until(condition: Callable[[], bool], seconds: float = 10.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.01)
    return False


def test_reacquiring_a_held_lock_is_refused_at_once(tmp_path: Path) -> None:
    target = tmp_path / "state.json"
    lock = tmp_path / ".state.json.lock"
    with files.exclusive_lock(lock):
        assert not is_locked(
            Path(f"{lock}.turn")
        )  # the turnstile is dropped once the lock is held
        started = time.monotonic()
        raises("state_lock_reentrant", lambda: files.exclusive_lock(lock).__enter__())
        raises(
            "state_lock_reentrant",
            lambda: files.update_state(target, lambda value: {"x": 1}),
        )
        assert time.monotonic() - started < 0.5
        acquired = threading.Event()

        def other_thread() -> None:
            # Another thread is not re-entry: it waits its turn like another process.
            with files.exclusive_lock(lock, timeout_s=None):
                acquired.set()

        thread = threading.Thread(target=other_thread)
        thread.start()
        assert not acquired.wait(0.3)
    assert acquired.wait(5)
    thread.join(timeout=5)
    assert files.update_state(target, lambda value: {"x": 1}) == {
        "x": 1
    }  # free again once released


def test_one_budget_covers_turnstile_and_lock(
    tmp_path: Path, procs: ProcsLike, fs_type: str
) -> None:
    lock = tmp_path / ".state.json.lock"
    holder = procs.start("hold-lock", str(lock))
    wait_ready(holder)
    for _ in range(2):
        started = time.monotonic()
        error = raises(
            "state_lock_busy",
            lambda: files.exclusive_lock(lock, timeout_s=0.3).__enter__(),
        )
        waited = time.monotonic() - started
        assert 0.28 <= waited
        assert (
            isinstance(error.detail["waited_ms"], int)
            and 280 <= error.detail["waited_ms"]
        )
        if os.environ.get("CI", "").lower() in ("true", "1"):
            assert waited < 1.0
            assert error.detail["waited_ms"] < 1000
        if not is_locked(Path(f"{lock}.turn")):
            # Second round: another waiter holds the turnstile, so the budget is spent there instead.
            waiter = procs.start("wait-lock", str(lock))
            assert wait_until(lambda: is_locked(Path(f"{lock}.turn")))
            assert waiter.poll() is None


def test_turnstile_and_lock_holders_that_die(
    tmp_path: Path, procs: ProcsLike, fs_type: str
) -> None:
    """The turnstile holder dies while it waits: the next waiter proceeds. The lock holder dies: the waiter at the
    turnstile gets the lock."""
    lock = tmp_path / ".state.json.lock"
    turn = Path(f"{lock}.turn")
    holder = procs.start("hold-lock", str(lock))
    wait_ready(holder)
    first = procs.start("wait-lock", str(lock))
    assert wait_until(
        lambda: is_locked(turn)
    )  # first waiter holds the turnstile, waiting on the lock
    second = procs.start("wait-lock", str(lock))
    time.sleep(0.3)
    assert second.poll() is None
    first.kill()
    first.wait(timeout=30)
    assert wait_until(
        lambda: is_locked(turn)
    )  # the turnstile passed to the second waiter
    holder.kill()
    holder.wait(timeout=30)
    assert second.stdout is not None
    assert second.stdout.readline().strip() == "acquired"
    assert not is_locked(turn)
    second.kill()
    second.wait(timeout=30)
    with files.exclusive_lock(lock, timeout_s=1):
        pass


def test_a_looping_writer_cannot_starve_a_caller(
    tmp_path: Path, procs: ProcsLike, fs_type: str
) -> None:
    """One process updates the file in a tight loop; a caller with the default budget always gets its turn."""
    target = tmp_path / "state.json"
    stop = tmp_path / "stop"
    writer = procs.start("hammer", str(target), str(stop))
    wait_ready(writer)
    waits: list[float] = []

    def mark(value: files.JSON) -> files.JSON:
        assert isinstance(value, dict)
        seen = value.get("caller", 0)
        assert isinstance(seen, int)
        return {**value, "caller": seen + 1}

    try:
        for _ in range(20):
            started = time.monotonic()
            files.update_state(
                target, mark
            )  # the default 5 s budget: a busy error fails the test
            waits.append(time.monotonic() - started)
            time.sleep(0.02)
    finally:
        stop.touch()
        writer.wait(timeout=60)
    state = files.read_state(target)
    assert (
        isinstance(state, dict)
        and state["caller"] == 20
        and isinstance(state["n"], int)
        and state["n"] > 0
    )
    if os.environ.get("CI", "").lower() in ("true", "1"):
        assert sorted(waits)[18] < 2.0


def test_two_threads_share_a_lock_without_refusal(tmp_path: Path) -> None:
    """Two threads of one process, 2 x 200 increments: every one lands, and neither is ever refused."""
    target = tmp_path / "state.json"
    errors: list[str] = []

    def bump(value: files.JSON) -> files.JSON:
        assert isinstance(value, dict)
        current = value.get("n", 0)
        assert isinstance(current, int)
        return {**value, "n": current + 1}

    def work() -> None:
        try:
            for _ in range(200):
                files.update_state(target, bump, timeout_s=None)
        except HarnessError as error:
            errors.append(error.code)

    threads = [threading.Thread(target=work) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=300)
    assert errors == []
    assert files.read_state(target) == {"n": 400}


def test_a_forked_child_starts_with_no_held_locks(
    tmp_path: Path, procs: ProcsLike
) -> None:
    lock = tmp_path / ".state.json.lock"
    other = tmp_path / ".other.json.lock"
    out, _ = procs.start("fork-check", str(lock), str(other)).communicate(timeout=60)
    assert json.loads(out) == {
        "parent_held": 1,
        "child_held": 0,
        "child_same_lock": "state_lock_busy",
        "child_other_lock": "ok",
        "child_exit": 0,
    }


@pytest.mark.parametrize("permissions", [0o550, 0o555, 0o655])
def test_private_dir_never_restores_owner_bits(
    tmp_path: Path, permissions: int
) -> None:
    folder = tmp_path / "locked"
    folder.mkdir()
    folder.chmod(permissions)
    try:
        raises("file_permission_denied", lambda: files.ensure_private_dir(folder))
        assert mode(folder) == permissions
    finally:
        folder.chmod(0o700)


@pytest.mark.parametrize("exists", [True, False])
@pytest.mark.parametrize("new", [True, 1.0])
def test_state_preserves_json_type_transitions(
    tmp_path: Path, exists: bool, new: bool | float
) -> None:
    path = tmp_path / "state.json"
    initial: files.JSON = {"nested": [1, 0]}
    if exists:
        path.write_text(json.dumps(initial), encoding="utf-8")
    expected: files.JSON = {"nested": [new, type(new)(0)]}
    files.update_state(path, lambda _: expected, default=initial)
    assert json.dumps(files.read_state(path)) == json.dumps(expected)
    files.update_state(path, lambda _: initial)
    assert json.dumps(files.read_state(path)) == json.dumps(initial)


@pytest.mark.parametrize("after_publish", [False, True])
def test_atomic_write_leaves_another_writers_temp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, after_publish: bool
) -> None:
    target = tmp_path / "state"
    temp = tmp_path / (".state." + "a" * 16 + ".tmp")

    def collision(n: int) -> str:
        return "a" * (2 * n)

    monkeypatch.setattr("secrets.token_hex", collision)
    if after_publish:

        def fail_dir_sync(fd: int) -> None:
            if target.exists():
                temp.write_bytes(b"other")
                raise OSError(errno.EIO, "sync")

        monkeypatch.setattr(files, "_sync", fail_dir_sync)
    else:
        temp.write_bytes(b"other")
    raises("file_io_error", lambda: files.atomic_write(target, b"mine"))
    assert temp.read_bytes() == b"other"
    assert target.exists() == after_publish


def test_write_all_retries_only_the_unwritten_suffix() -> None:
    with mock.patch.object(os, "write", side_effect=[2, 2, 1]) as write:
        files.write_all(-1, b"")
        write.assert_not_called()
        files.write_all(-1, b"abcde")
    assert write.call_args_list == [
        mock.call(-1, b"abcde"),
        mock.call(-1, b"cde"),
        mock.call(-1, b"e"),
    ]
    assert "write_all" in files.__all__


def test_write_all_stops_on_zero_progress() -> None:
    with mock.patch.object(os, "write", side_effect=[1, 0]) as write:
        with pytest.raises(OSError) as caught:
            files.write_all(-1, b"abc")
    assert caught.value.errno == errno.EIO
    assert write.call_args_list == [mock.call(-1, b"abc"), mock.call(-1, b"bc")]


def test_zero_write_stops_with_io_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    attempts = 0

    def stalled(fd: int, data: object) -> int:
        nonlocal attempts
        attempts += 1
        assert attempts == 1, "retried without progress"
        return 0

    with monkeypatch.context() as patch:
        patch.setattr(os, "write", stalled)
        error = raises(
            "file_io_error", lambda: files.atomic_write(tmp_path / "state", b"x")
        )
    assert error.detail["errno"] == "EIO"
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("shared", [False, True])
def test_unlimited_turnstile_blocks_in_kernel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shared: bool
) -> None:
    lock = tmp_path / "state.lock"
    calls: list[int] = []
    waiting = threading.Event()
    operation = files.shared_lock if shared else files.exclusive_lock
    real = fcntl.flock

    def record(fd: int, mode: int) -> None:
        calls.append(mode)
        waiting.set()
        real(fd, mode)

    def waiter() -> None:
        with operation(lock, timeout_s=None):
            pass

    with Path(f"{lock}.turn").open("wb") as turn:
        real(turn, fcntl.LOCK_EX)
        monkeypatch.setattr(fcntl, "flock", record)
        thread = threading.Thread(target=waiter)
        thread.start()
        assert waiting.wait(5)
        thread.join(timeout=0.15)
        assert thread.is_alive()
    thread.join(timeout=5)
    assert not thread.is_alive()
    assert calls == [
        fcntl.LOCK_EX,
        fcntl.LOCK_SH if shared else fcntl.LOCK_EX,
        fcntl.LOCK_UN,
    ]


@pytest.mark.parametrize("turnstile", [False, True])
@pytest.mark.parametrize(
    "fs_type,kind",
    [
        (0x6969, "nfs"),
        (0x65735546, "fuse"),
        (0xFF534D42, "cifs"),
        (0xFE534D42, "smb2"),
        (0x517B, "smb"),
        (0x01021997, "9p"),
        (0x00C36400, "ceph"),
        (0x0BD00BD0, "lustre"),
        (0x5346414F, "afs"),
        (0x6B414653, "afs"),
        (b"nfs", "nfs"),
        (b"macfuse", "fuse"),
        (b"smbfs", "smbfs"),
        (b"afpfs", "afpfs"),
        (b"webdav", "webdav"),
        (0xEF53, None),  # ext4
        (0x58465342, None),  # xfs
        (0x9123683E, None),  # btrfs
        (0x2FC12FC1, None),  # zfs
        (0x01021994, None),  # tmpfs
        (0x794C7630, None),  # overlayfs
        (0x12345678, None),  # unlisted
        (b"apfs", None),
        (b"unlisted", None),
    ],
)
def test_lock_filesystem_on_each_descriptor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fs_type: int | bytes,
    kind: str | None,
    turnstile: bool,
) -> None:
    calls = 0

    def probe(fd: int, buffer: ctypes.Array[ctypes.c_char]) -> int:
        nonlocal calls
        calls += 1
        selected = calls == (2 if turnstile else 1)
        if isinstance(fs_type, int):
            ctypes.c_ulong.from_buffer(buffer).value = fs_type if selected else 0xEF53
        else:
            buffer[72:88] = (fs_type if selected else b"apfs").ljust(16, b"\0")
        return 0

    library = SimpleNamespace(fstatfs=probe)
    setattr(library, "fstatfs$INODE64", probe)
    with monkeypatch.context() as patch:
        patch.setattr(
            sys, "platform", "linux" if isinstance(fs_type, int) else "darwin"
        )
        patch.setattr(files, "_LIBC", library)
        if kind is None:
            with files.exclusive_lock(tmp_path / "lock"):
                assert calls == 2
            return
        with (
            pytest.raises(HarnessError) as caught,
            files.exclusive_lock(tmp_path / "lock"),
        ):
            pass
    assert caught.value.code == "state_lock_unsupported"
    assert caught.value.detail == {"filesystem": kind}
    assert calls == (2 if turnstile else 1)


def test_filesystem_probe_signature_set_once_at_import(tmp_path: Path) -> None:
    writes: list[tuple[str, object]] = []

    class Probe:
        def __setattr__(self, name: str, value: object) -> None:
            writes.append((name, value))

        def __call__(self, fd: int, buffer: ctypes.Array[ctypes.c_char]) -> int:
            if sys.platform == "darwin":
                buffer[72:88] = b"apfs".ljust(16, b"\0")
            else:
                ctypes.c_ulong.from_buffer(buffer).value = 0xEF53
            return 0

    probe = Probe()
    library = SimpleNamespace(fstatfs=probe)
    setattr(library, "fstatfs$INODE64", probe)
    # Execute a fresh import without registering a second persistent fork hook.
    with (
        mock.patch.object(ctypes, "CDLL", return_value=library),
        mock.patch.object(os, "register_at_fork"),
    ):
        module = runpy.run_path(files.__file__)
    expected = [
        ("argtypes", [ctypes.c_int, ctypes.c_void_p]),
        ("restype", ctypes.c_int),
    ]
    assert writes == expected
    for lock in ("exclusive_lock", "shared_lock"):
        with module[lock](tmp_path / "lock"):
            pass
    assert writes == expected


def test_missing_filesystem_probe_fails_loudly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(files, "_LIBC", object())
    with pytest.raises(HarnessError) as caught, files.shared_lock(tmp_path / "lock"):
        pass
    assert caught.value.code == "state_lock_failed"
    assert caught.value.detail["errno"] == "ENOSYS"


@pytest.mark.parametrize("failure", [errno.ENOTSUP, errno.EINVAL, errno.ENOTTY, None])
def test_full_sync_fallback_is_reported(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failure: int | None,
) -> None:
    def unsupported(fd: int, command: int) -> int:
        assert failure is not None
        raise OSError(failure, "private")

    calls: list[int] = []
    with monkeypatch.context() as patch:
        patch.setattr(sys, "platform", "darwin")
        patch.setattr(
            fcntl, "F_FULLFSYNC", 123 if failure is not None else None, raising=False
        )
        patch.setattr(fcntl, "fcntl", unsupported)
        patch.setattr(os, "fsync", calls.append)
        files.atomic_write(tmp_path / "state", b"ok")
    assert len(calls) == 2
    assert "file_full_sync_unavailable" in caplog.text
    assert "private" not in caplog.text and str(tmp_path) not in caplog.text
