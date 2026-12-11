"""Subprocess bodies for the concurrency and crash tests. Not a test module: the tests run it as a script.

Usage: ``python worker_procs.py <command> <args...>``. Each command prints one JSON line when it has something to
report, and the long-lived ones print ``ready`` first, then block until the test kills them.
"""

import hashlib
import json
import os
import sys
import time
from pathlib import Path

from harness_core import clock, files, journal


def journal_append(
    directory: str, session: str, writer: str, count: str, mode: str
) -> None:
    """Append ``count`` lines, sizes cycling from tiny to just under the bound, plus a few over it (spills)."""
    tz = clock.zone("UTC")
    writer_obj = journal.JournalWriter(Path(directory), tz=tz)
    total = int(count)
    sizes = [10, 300, 4_000, 16_000, journal.LINE_MAX - 400, journal.LINE_MAX + 5_000]
    for index in range(total):
        size = sizes[index % len(sizes)]
        text = f"{writer}:{index}:" + ("x" * size)
        if mode == "atomic":
            writer_obj.append(
                session=session,
                kind="person",
                provider="claude",
                text=text,
                source="UserPromptSubmit",
            )
        else:
            # Red calibration: the same line, written in two system calls.
            line = journal.encode_line(
                at=clock.utc_stamp(time.time_ns()),
                kind="person",
                provider="claude",
                session=session,
                text=text[: journal.LINE_MAX // 2],
                source="UserPromptSubmit",
            )
            day = clock.local_date(time.time_ns(), tz).isoformat()
            folder = Path(directory) / session
            folder.mkdir(parents=True, exist_ok=True)
            fd = os.open(
                folder / f"{day}.jsonl", os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600
            )
            try:
                half = len(line) // 2
                os.write(fd, line[:half])
                os.sched_yield()
                time.sleep(0.0001)
                os.write(fd, line[half:])
            finally:
                os.close(fd)


def state_increment(path: str, count: str, mode: str) -> None:
    """Increment a counter ``count`` times, with the lock or (red calibration) without it."""

    def bump(value: files.JSON) -> files.JSON:
        assert isinstance(value, dict)
        current = value.get("n", 0)
        assert isinstance(current, int)
        return {**value, "n": current + 1}

    for _ in range(int(count)):
        if mode == "locked":
            files.update_state(
                path, bump, timeout_s=None
            )  # no limit: the test bounds the run
        else:
            value = files.read_state(path)
            time.sleep(0.0005)
            files.atomic_write(
                path, (json.dumps(bump(value)) + "\n").encode(), durable=False
            )


def replace_loop(path: str, count: str, mode: str) -> None:
    """Replace a JSON file ``count`` times, atomically or (red calibration) in place, in two writes."""
    for index in range(int(count)):
        payload = (json.dumps({"i": index, "pad": "p" * 20_000}) + "\n").encode()
        if mode == "atomic":
            files.atomic_write(path, payload, durable=False)
        else:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                os.write(fd, payload[:100])
                os.sched_yield()
                os.write(fd, payload[100:])
            finally:
                os.close(fd)


def read_loop(path: str, seconds: str) -> None:
    """Read the file over and over; report how many reads were not one complete JSON value."""
    deadline = time.monotonic() + float(seconds)
    reads = bad = 0
    while time.monotonic() < deadline:
        try:
            data = Path(path).read_bytes()
        except FileNotFoundError:
            continue
        reads += 1
        try:
            json.loads(data)
        except ValueError:
            bad += 1
    print(json.dumps({"reads": reads, "bad": bad}), flush=True)


def pause_before_rename(path: str) -> None:
    """Write through atomic_write, but stop between the fsync and the rename until killed."""
    real_replace = os.replace

    def blocked(*args: object, **kwargs: object) -> None:
        print("ready", flush=True)
        time.sleep(3600)
        real_replace(*args, **kwargs)  # pyright: ignore[reportArgumentType, reportCallIssue]

    os.replace = blocked
    files.atomic_write(path, b'{"new": true}\n')


def hold_lock(lock_path: str) -> None:
    with files.exclusive_lock(lock_path, timeout_s=10):
        print("ready", flush=True)
        time.sleep(3600)


def wait_lock(lock_path: str) -> None:
    """Wait for the lock without a limit, say so once it is held, then hold it until killed."""
    with files.exclusive_lock(lock_path, timeout_s=None):
        print("acquired", flush=True)
        time.sleep(3600)


def hammer(path: str, stop: str) -> None:
    """Update the state file in a tight loop, waiting without a limit, until the stop file exists."""

    def bump(value: files.JSON) -> files.JSON:
        assert isinstance(value, dict)
        current = value.get("n", 0)
        assert isinstance(current, int)
        return {**value, "n": current + 1}

    print("ready", flush=True)
    while not os.path.exists(stop):
        files.update_state(path, bump, timeout_s=None)


def fork_check(lock_path: str, other_path: str) -> None:
    """Fork inside a held lock; the child reports what it sees through a pipe."""
    from harness_core.errors import HarnessError

    result: dict[str, object] = {}
    with files.exclusive_lock(lock_path):
        result["parent_held"] = len(files._held)  # pyright: ignore[reportPrivateUsage]
        read_end, write_end = os.pipe()
        child = os.fork()
        if child == 0:
            os.close(read_end)
            seen: dict[str, object] = {"child_held": len(files._held)}  # pyright: ignore[reportPrivateUsage]
            try:
                with files.exclusive_lock(lock_path, timeout_s=0):
                    seen["child_same_lock"] = "acquired"
            except HarnessError as error:
                seen["child_same_lock"] = error.code
            try:
                with files.exclusive_lock(other_path, timeout_s=1):
                    seen["child_other_lock"] = "ok"
            except HarnessError as error:
                seen["child_other_lock"] = error.code
            os.write(write_end, json.dumps(seen).encode())
            os._exit(0)
        os.close(write_end)
        with os.fdopen(read_end, "rb") as reader:
            result.update(json.loads(reader.read()))
        _, status = os.waitpid(child, 0)
        result["child_exit"] = os.waitstatus_to_exitcode(status)
    print(json.dumps(result), flush=True)


def digest(path: str) -> None:
    print(hashlib.sha256(Path(path).read_bytes()).hexdigest(), flush=True)


COMMANDS = {
    "journal-append": journal_append,
    "state-increment": state_increment,
    "replace-loop": replace_loop,
    "read-loop": read_loop,
    "pause-before-rename": pause_before_rename,
    "hold-lock": hold_lock,
    "wait-lock": wait_lock,
    "hammer": hammer,
    "fork-check": fork_check,
    "digest": digest,
}

if __name__ == "__main__":
    COMMANDS[sys.argv[1]](*sys.argv[2:])
