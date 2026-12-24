"""Teardown for short-lived CLI helpers started in a private session."""

import os
import signal
import subprocess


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
