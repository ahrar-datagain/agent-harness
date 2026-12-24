"""Own a disposable merge object directory, even if the caller is killed.

Run with an isolated Python interpreter. Git receives the caller's stdin
and stdout directly. Its process group never includes the cleanup owner.
"""

import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

# Isolated Python knows only what is installed. A caller that was found another way would
# meet another version there, or none.
_COMPARE = """
import runpy, sys
place = sys.argv.pop(1)
place in sys.path or sys.path.insert(0, place)
runpy.run_module("harness_core.merge_preview", run_name="__main__")
"""


def main() -> int:
    parent, workspace_id, budget, scratch, *git_args = sys.argv[1:]
    stopping = False

    def request_stop(_signum: int, _frame: object) -> None:
        # A request can arrive while Popen is still acquiring the Git PID.
        # Unwind only after its cleanup handler is in place.
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, request_stop)
    deadline = time.monotonic() + float(budget)
    prefix = f"harness-{workspace_id}-preview-{parent}-{time.time_ns()}-"
    try:
        private = tempfile.TemporaryDirectory(dir=scratch, prefix=prefix)
    except FileNotFoundError:
        return 3
    except OSError:
        return 2
    try:
        with private as folder:
            original = os.lstat(folder)
            env = dict(os.environ, GIT_OBJECT_DIRECTORY=folder)
            command = (
                [
                    sys.executable,
                    "-I",
                    "-B",
                    "-c",
                    _COMPARE,
                    str(Path(__file__).parents[1]),
                    *git_args[1:],
                ]
                if git_args[0] == "--compare"
                else ["git", *git_args]
            )
            with subprocess.Popen(command, env=env, start_new_session=True) as child:
                try:
                    while child.poll() is None:
                        if stopping:
                            return 143
                        if os.getppid() != int(parent) or time.monotonic() >= deadline:
                            return 124
                        try:
                            child.wait(timeout=0.2)
                        except subprocess.TimeoutExpired:
                            continue
                    if not os.path.samestat(original, os.lstat(folder)):
                        return 2
                    return 0 if child.returncode == 0 else 1
                finally:
                    try:
                        os.killpg(child.pid, signal.SIGKILL)
                    except ProcessLookupError, PermissionError:
                        # macOS says the second one of a group that has ended.
                        pass
                    child.wait(timeout=5)
    except OSError:
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
