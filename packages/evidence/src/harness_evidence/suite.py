"""Private, disk-backed test runs. Start this supervisor before the test interpreter."""

import argparse
import math
import os
import subprocess
import time
from pathlib import Path

from harness_core.errors import HarnessError
from harness_core.suite_home import Inputs, environment


def _exited(child: subprocess.Popen[bytes]) -> bool:
    if hasattr(os, "waitid"):
        return (
            os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
            is not None
        )
    return child.poll() is not None


def _foreground(
    argv: list[str],
    timeout: float | None,
    progress: int | None,
    parent: Path | None,
    inputs: Inputs,
) -> int:
    """Supervise a command on the caller's terminal, including cleanup on signals."""
    # Keep supervision in this launcher. run.py itself is part of every check
    # receipt's adapter digest. Use its process primitives without changing it.
    from .run import _children, _elapsed, _ownership, _reap, _signals  # pyright: ignore[reportPrivateUsage]

    with (
        _signals() as stop,
        _ownership() as prior,
        environment(parent=parent, inputs=inputs, progress=progress) as env,
    ):
        if stop:
            return 128 + stop[0]
        start = _elapsed()[0]
        sweep = time.monotonic() + 1
        child = subprocess.Popen(
            argv,
            env=env,
            pass_fds=() if progress is None else (progress,),
            start_new_session=True,
        )
        exited = False
        try:
            while not stop:
                if _exited(child):
                    exited = True
                    break
                if timeout is not None and _elapsed()[0] - start >= timeout:
                    break
                if prior is not None and time.monotonic() >= sweep:
                    # Long suites adopt exited helpers (e.g. Git maintenance).
                    # Hold the leader for _reap and leave live children alone.
                    for pid in _children() - prior - {child.pid}:
                        os.waitpid(pid, os.WNOHANG)
                    sweep = time.monotonic() + 1
                time.sleep(0.01)
        finally:
            code, verified, _, left = _reap(child, prior, exited=exited)
        if not verified or left:
            raise HarnessError("check_ownership")
    if stop:
        return 128 + stop[0]
    if not exited:
        return 124
    return code if code >= 0 else 128 - code


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--timeout", type=float)
    parser.add_argument(
        "--temp-root", type=Path, help="Parent for a new private run directory on disk"
    )
    parser.add_argument(
        "--wheel-cache", type=Path, help="Clean uv cache from the locked workspace sync"
    )
    parser.add_argument(
        "--browser-module", type=Path, help="Prepared playwright-core directory"
    )
    parser.add_argument(
        "--chrome-bin", type=Path, help="Browser executable for browser tests"
    )
    parser.add_argument("--progress-fd", type=int)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    command = args.command
    if command[:1] == ["--"]:
        command = command[1:]
    if not command:
        parser.error("supply a command after --")
    if args.timeout is not None and (
        not math.isfinite(args.timeout) or args.timeout <= 0
    ):
        parser.error("--timeout must be positive and finite")
    if args.progress_fd is not None and args.progress_fd < 3:
        parser.error("--progress-fd must be a dedicated descriptor")
    try:
        return _foreground(
            command,
            args.timeout,
            args.progress_fd,
            args.temp_root,
            Inputs(args.wheel_cache, args.browser_module, args.chrome_bin),
        )
    except (OSError, HarnessError, subprocess.SubprocessError) as exc:
        parser.exit(2, f"Could not run the isolated suite: {exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
