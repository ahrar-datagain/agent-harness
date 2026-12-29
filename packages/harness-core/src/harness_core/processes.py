import os
import shutil
import signal
import subprocess
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Final

APART_S: Final = 6 * 3600
_MOVES_S: Final = 2.0
_LISTENER: Final = "/harness-listener.service"


def apart(command: Sequence[str], *, idle: bool = False) -> subprocess.Popen[bytes]:  # fmt: skip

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
            "--description=Harness, in the background",
            f"--property=RuntimeMaxSec={APART_S}",
            *(("--property=CPUWeight=idle",) if idle else ()),
            "--",
        )
        if _has_moved(child):
            return child
    return begin()


def _has_moved(child: subprocess.Popen[bytes]) -> bool:
    here = _unit("self")
    if here.endswith(_LISTENER):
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
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError, PermissionError:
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
        return False
