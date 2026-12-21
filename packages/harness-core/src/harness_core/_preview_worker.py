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


def main() -> int:
    parent, workspace_id, budget, *git_args = sys.argv[1:]
    deadline = time.monotonic() + float(budget)
    prefix = f"harness-{workspace_id}-preview-{parent}-{time.time_ns()}-"
    try:
        with tempfile.TemporaryDirectory(dir="/dev/shm", prefix=prefix) as folder:
            env = dict(os.environ, GIT_OBJECT_DIRECTORY=folder)
            with subprocess.Popen(
                ["git", *git_args], env=env, start_new_session=True
            ) as child:
                try:
                    while child.poll() is None:
                        if os.getppid() != int(parent) or time.monotonic() >= deadline:
                            return 124
                        try:
                            child.wait(timeout=0.2)
                        except subprocess.TimeoutExpired:
                            continue
                    return 0 if child.returncode == 0 else 1
                finally:
                    try:
                        os.killpg(child.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    child.wait(timeout=5)
    except OSError:
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
