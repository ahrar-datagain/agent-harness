"""Private, disk-backed test runs. Start this supervisor before the test interpreter."""

import argparse
import contextlib
import math
import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Generator
from pathlib import Path

import harness_core
from harness_core.errors import HarnessError

_PARENT = "_AGENT_TEST_PARENT"


def filesystem_type(path: Path) -> str:
    """The filesystem type under ``path``: ``stat -f -c %T`` on Linux, the mount table on macOS."""
    if sys.platform.startswith("linux"):
        result = subprocess.run(
            ["/usr/bin/stat", "-f", "-c", "%T", str(path)],
            env={"LANG": "C"},
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
        return result.stdout.strip()
    result = subprocess.run(
        ["/sbin/mount"],
        env={"LANG": "C"},
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    )
    best, kind = "", "unknown"
    real = os.path.realpath(path)
    for line in result.stdout.splitlines():
        # "<device> on <mount point> (<type>, <options>)"
        if " on " not in line or " (" not in line:
            continue
        point = line.split(" on ", 1)[1].rsplit(" (", 1)[0]
        if (real == point or real.startswith(point.rstrip("/") + "/")) and len(
            point
        ) > len(best):
            best, kind = point, line.rsplit(" (", 1)[1].split(",", 1)[0].rstrip(")")
    return kind


def _disk() -> Path:
    # Never use the caller's TMPDIR. Short paths also leave room for Unix sockets.
    for folder in (Path("/tmp"), Path("/var/tmp")):
        if os.access(folder, os.W_OK | os.X_OK) and filesystem_type(
            folder.resolve()
        ) not in {"tmpfs", "ramfs", "unknown", ""}:
            return folder.resolve()
    raise OSError("Tests require a writable disk-backed /tmp or /var/tmp")


def directories(root: Path) -> dict[str, str]:
    home, temp = root / "home", root / "tmp"
    home.mkdir(mode=0o700)
    temp.mkdir(mode=0o700)
    return dict(HOME=str(home), TMPDIR=str(temp), TMP=str(temp), TEMP=str(temp))


def _path(root: Path) -> str:
    # Include individual tools, never the developer's entire search path.
    tools = root / "bin"
    tools.mkdir(mode=0o700)
    for name in ("git", "uv", "node", "npm", "ffmpeg", "ffprobe", "timeout"):
        binary = shutil.which(name)
        if binary and os.path.isabs(binary):
            (tools / name).symlink_to(binary)
    return os.pathsep.join((str(Path(sys.executable).parent), str(tools), os.defpath))


@contextlib.contextmanager
def environment(*, progress: int | None = None) -> Generator[dict[str, str]]:
    """Construct from scratch. XDG and tool defaults must follow HOME, even if replaced."""
    with tempfile.TemporaryDirectory(prefix="ah-", dir=_disk()) as folder:
        root = Path(folder)
        env = directories(root)
        env.update(
            PATH=_path(root),
            LANG="C.UTF-8",
            PYTHONNOUSERSITE="1",
            PYTHONDONTWRITEBYTECODE="1",
            PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
            PYTEST_ADDOPTS=f"-o cache_dir={root}/cache --basetemp={root}/cases",
        )
        env[_PARENT] = str(os.getpid())
        if "CI" in os.environ:
            env["CI"] = os.environ["CI"]
        if progress is not None:
            env["HARNESS_PROGRESS_FD"] = str(progress)
            env["PYTHONPATH"] = str(
                Path(harness_core.__file__).parent / "_verify_plugins"
            )
        yield env


def entered() -> bool:
    """Consume the supervisor marker. A nested pytest needs a new run."""
    if os.environ.pop(_PARENT, None) != str(os.getppid()):
        return False
    os.environ.pop("PYTEST_ADDOPTS", None)
    return True


def _exited(child: subprocess.Popen[bytes]) -> bool:
    if hasattr(os, "waitid"):
        return (
            os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
            is not None
        )
    return child.poll() is not None


def _foreground(argv: list[str], timeout: float | None, progress: int | None) -> int:
    """Supervise a command on the caller's terminal, including cleanup on signals."""
    # Keep supervision in this launcher. run.py itself is part of every check
    # receipt's adapter digest. Use its process primitives without changing it.
    from .run import _children, _elapsed, _ownership, _reap, _signals  # pyright: ignore[reportPrivateUsage]

    with (
        _signals() as stop,
        _ownership() as prior,
        environment(progress=progress) as env,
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
        return _foreground(command, args.timeout, args.progress_fd)
    except (OSError, HarnessError, subprocess.SubprocessError) as exc:
        parser.exit(2, f"Could not run the isolated suite: {exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
