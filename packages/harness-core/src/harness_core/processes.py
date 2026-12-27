"""Programs that we start: one that goes on when whoever has begun it is gone (`apart`), and the end of short-lived ones."""

import os
import shutil
import signal
import subprocess
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Final

APART_S: Final = 6 * 3600
"""So long one may run. All of ours end much sooner by themselves."""
_MOVES_S: Final = 2.0
_LISTENER: Final = "/harness-listener.service"


def apart(command: Sequence[str], *, idle: bool = False) -> subprocess.Popen[bytes]:  # fmt: skip
    """Begin a program that nobody waits for, and that goes on when whoever has asked is gone.

    A new session alone isn't enough. Where a clean-up watches the agents, it ends all that a command of theirs leaves running,
    unless that has a unit of its own. So it gets one, which also keeps its memory out of the listener's. It's a scope: the same
    process with the same surroundings, only that the service manager holds it. A Mac has no such manager. There, and where it
    doesn't answer, the program runs as it is. `idle`: only with what no other program wants. To be nice says nothing outside of its own unit."""

    # Where nobody holds units, this is all there is.
    last = ("nice", "-n", "19") if idle else ()

    def begin(*before: str) -> subprocess.Popen[bytes]:
        return subprocess.Popen(
            [*before, *last, *command],
            env={"XDG_RUNTIME_DIR": f"/run/user/{os.getuid()}", **os.environ},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            cwd="/",
            start_new_session=True,
        )

    if manager := shutil.which("systemd-run"):
        child = begin(
            *(manager, "--user", "--scope", "--quiet", "--collect"),
            # Without one of its own the whole call would stand in the journal, with what it is about.
            "--description=Harness, in the background",
            f"--property=RuntimeMaxSec={APART_S}",
            *(("--property=CPUWeight=idle",) if idle else ()),
            "--",
        )
        if _has_moved(child):
            return child
    return begin()


def _has_moved(child: subprocess.Popen[bytes]) -> bool:
    """Whether it runs in its unit. That takes some 40 ms, and only then may the command of an agent end."""
    here = _unit("self")
    if here.endswith(_LISTENER):
        # A service: it has a manager, and nobody clears up after it. So no hook waits for this.
        return True
    until = time.monotonic() + _MOVES_S
    while (code := child.poll()) is None:
        if _unit(child.pid) not in ("", here):
            return True
        if time.monotonic() > until:
            child.kill()
            child.wait()
            return False
        time.sleep(0.005)
    return code == 0


def _unit(pid: int | str) -> str:
    try:
        return Path(f"/proc/{pid}/cgroup").read_text().strip()
    except OSError:
        return ""


def finish_group(
    process: subprocess.Popen[bytes] | subprocess.Popen[str], *, timeout: float = 5
) -> None:
    """Call only for our own start_new_session=True process, on every exit.

    A wrapper can exit successfully after its children close all three pipes.
    communicate() alone then leaves those children running.
    """
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError, PermissionError:
        # macOS can return EPERM for a group of already exited children.
        if process.poll() is None:
            process.kill()
    process.wait(timeout=timeout)


def alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OverflowError:
        # No process has such a number. It comes from a damaged file.
        return False
