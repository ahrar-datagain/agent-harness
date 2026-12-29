"""Cancel earlier checks of the same command, worktree and agent when the commit changes.

Checks of one commit hold the same file open. Replacing it unlinks the old file, so every earlier
check can notice even if the new check has already finished. Each caller stops only its own work.
"""

import fcntl
import hashlib
import json
import os
import sys
import threading
from collections.abc import Generator
from contextlib import contextmanager

from harness_core import files, paths
from harness_core.errors import HarnessError, os_error
from harness_core.run_service import Stop


def name_of(thread: str, *parts: object) -> str:
    """Keep the arguments themselves out of the state folder."""
    return hashlib.sha256(json.dumps([thread, *parts]).encode()).hexdigest()


class Mine:
    def __init__(self, fd: int = -1, older: bool = False) -> None:
        self.fd, self.older = fd, older

    def taken(self) -> bool:
        return self.fd >= 0 and not os.fstat(self.fd).st_nlink


@contextmanager
def only(
    config: paths.HarnessPaths, name: str, commit: str, stop: Stop
) -> Generator[Mine]:
    """Only registration and cleanup take the lock. A slow check never holds up its replacement. A record that can't be removed
    is replaced at the next start, and the command still has its result."""
    if not name:
        yield Mine()
        return
    folder = files.ensure_private_dir(
        config.state / "room" / "newest", base=config.state
    )
    at, lock = folder / name, folder / "lock"
    with files.exclusive_lock(lock):
        held = files.lock_is_held(at, or_shared=True)
        older = held and files.read_bytes(at) != commit.encode()
        if older or not held:
            files.atomic_write(at, commit.encode(), durable=False)
        fd = -1
        try:
            fd = os.open(at, os.O_RDONLY | os.O_NOFOLLOW)
            fcntl.flock(fd, fcntl.LOCK_SH)
        except OSError as error:
            if fd >= 0:
                os.close(fd)
            raise os_error("state_lock", error, paths=[at]) from None
    mine, done = Mine(fd, older), threading.Event()

    def watch() -> None:
        while not done.wait(0.25):
            if mine.taken():
                stop.set()
                return

    watcher = threading.Thread(target=watch, daemon=True)
    watcher.start()
    try:
        yield mine
    finally:
        done.set()
        watcher.join()
        os.close(fd)
        try:
            with files.exclusive_lock(lock):
                if not files.lock_is_held(at, or_shared=True):
                    at.unlink(missing_ok=True)
        except (HarnessError, OSError) as error:
            why = (
                error.code if isinstance(error, HarnessError) else type(error).__name__
            )
            print(
                f"harness run: could not remove the check record ({why})",
                file=sys.stderr,
            )
