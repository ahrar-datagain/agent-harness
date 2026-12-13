"""Local command supervision. The parent owns time, process status and the private event pipe."""

import contextlib
import ctypes
import hashlib
import json
import math
import os
import re
import secrets
import selectors
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Generator
from dataclasses import asdict, dataclass
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile
from typing import BinaryIO

from harness_core import clock, terminal
from harness_core.errors import HarnessError

from . import pytest_events as events
from .workspace import SourceRoots

type Boundary = Callable[[], contextlib.AbstractContextManager[None]]


@dataclass(frozen=True)
class Execution:
    started: str
    finished: str
    code: int
    status: int
    cause: str
    cleaned: bool
    runtime: str
    report: events.Report | None
    gap: str | None
    left_count: int = 0
    remaining: int = 0


def resolve(argv: tuple[str, ...]) -> tuple[str, ...]:
    if not argv or not all(type(a) is str and a and "\0" not in a for a in argv):
        raise HarnessError("check_command")
    executable = shutil.which(argv[0])
    if not executable:
        raise HarnessError(
            "check_pinned_missing" if os.path.isabs(argv[0]) else "check_executable"
        )
    # Keep a venv's interpreter symlink. Resolving it would select a different site.
    return (os.path.abspath(executable), *argv[1:])


def direct(argv: tuple[str, ...]) -> bool:
    exe = Path(argv[0]).name
    return exe == "pytest" or (
        exe.startswith("python") and argv[1:3] == ("-m", "pytest")
    )


def runtime(argv: tuple[str, ...]) -> str:
    with open(argv[0], "rb") as fp:
        h = hashlib.file_digest(fp, "sha256")
    h.update(os.fsencode(argv[0]))
    h.update(sys.platform.encode())
    return h.hexdigest()


def adapter_version() -> str:
    h = hashlib.sha256()
    for path in (Path(__file__), Path(events.__file__)):
        h.update(path.read_bytes())
    return h.hexdigest()


def variables(names: tuple[str, ...]) -> dict[str, str]:
    fixed = {
        "PATH",
        "HOME",
        "TMPDIR",
        "LANG",
        "SHELL",
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "PIP_NO_INDEX",
        "UV_OFFLINE",
        "UV_PYTHON_DOWNLOADS",
        "npm_config_offline",
    }
    values: dict[str, str] = {}
    for name in names:
        if (
            not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name)
            or name in values
            or name in fixed
            or name.startswith(
                ("HARNESS_", "PYTHON", "PYTEST_", "LD_", "DYLD_", "XDG_")
            )
        ):
            raise HarnessError("check_env_name")
        if name not in os.environ:
            raise HarnessError("check_env_missing")
        values[name] = os.environ[name]
    return values


def _env(home: Path) -> dict[str, str]:
    return dict(
        PATH=os.environ.get("PATH", os.defpath),
        HOME=str(home),
        TMPDIR=str(home),
        LANG="C.UTF-8",
        PYTHONDONTWRITEBYTECODE="1",
        PIP_NO_INDEX="1",
        UV_OFFLINE="1",
        UV_PYTHON_DOWNLOADS="never",
        npm_config_offline="true",
    )


def _continuous() -> float:
    if sys.platform == "linux":
        return time.clock_gettime(time.CLOCK_BOOTTIME)
    if sys.platform == "darwin":
        libc = ctypes.CDLL(None)
        rate = (ctypes.c_uint32 * 2)()
        if libc.mach_timebase_info(ctypes.byref(rate)) != 0:
            raise OSError
        libc.mach_continuous_time.restype = ctypes.c_uint64
        return float(libc.mach_continuous_time()) * rate[0] / rate[1] / 1e9
    raise OSError


def _elapsed() -> tuple[float, bool]:
    try:
        return _continuous(), True
    except OSError, AttributeError, ZeroDivisionError:
        return time.monotonic(), False


@contextlib.contextmanager
def _signals() -> Generator[list[int]]:
    stop: list[int] = []

    def cancel(signum: int, _frame: object) -> None:
        if not stop:
            stop.append(signum)

    saved = {
        sig: signal.getsignal(sig)
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
    }
    try:
        for sig in saved:
            signal.signal(sig, cancel)
        yield stop
    finally:
        for sig, previous in saved.items():
            signal.signal(sig, previous)


def _children() -> set[int]:
    return set(map(int, Path("/proc/thread-self/children").read_text().split()))


@contextlib.contextmanager
def _ownership() -> Generator[set[int] | None]:
    # The CLI is the sole spawning thread. Only reap new, directly adopted children.
    if sys.platform != "linux":
        yield None
        return
    libc = ctypes.CDLL(None)
    old = ctypes.c_int()
    try:
        existing = _children()
        if libc.prctl(37, ctypes.byref(old), 0, 0, 0) or libc.prctl(36, 1, 0, 0, 0):
            raise OSError
    except OSError:
        raise HarnessError("check_ownership") from None
    try:
        yield existing
    finally:
        if libc.prctl(36, old.value, 0, 0, 0):
            raise HarnessError("check_ownership")


def _mac_group(pgid: int) -> set[int]:
    """The first call sizes the buffer. The second counts PIDs, including an unreaped leader."""
    lib = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
    listing = lib.proc_listpgrppids
    listing.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_int]
    listing.restype = ctypes.c_int
    ctypes.set_errno(0)
    capacity = listing(pgid, None, 0)
    if capacity < 0 or ctypes.get_errno():
        raise OSError
    if capacity == 0:
        return set()
    while True:
        pids = (ctypes.c_int * capacity)()
        ctypes.set_errno(0)
        count = listing(pgid, pids, ctypes.sizeof(pids))
        if count < 0 or ctypes.get_errno():
            raise OSError
        if count < capacity:
            return set(pids[:count])
        capacity *= 2


def _members(leader: int, existing: set[int] | None) -> set[int]:
    if existing is not None:
        return _children() - existing
    if sys.platform == "darwin":
        return _mac_group(leader)
    raise OSError


def _reap(
    child: subprocess.Popen[bytes], existing: set[int] | None, *, exited: bool
) -> tuple[int, bool, int, int]:
    # Hold the leader through the signal. Once reaped, only observe the old
    # group. Never send another group signal to a reusable numeric ID.
    verified = True
    lone_exit = False
    seen: set[int] = set()
    try:
        members = _members(child.pid, existing)
        verified = child.pid in members
        # macOS still lists a waitable leader but can return EPERM when
        # signaling a group containing only that already exited process.
        lone_exit = sys.platform == "darwin" and exited and members == {child.pid}
        seen.update(members - {child.pid})
    except OSError, ValueError, AttributeError:
        verified = False
    if child.returncode is None and not lone_exit:
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except OSError:
            verified = False
            child.kill()
    code = child.wait(timeout=5)
    until = time.monotonic() + 5
    while True:
        try:
            left = _members(child.pid, existing)
            seen.update(left)
            if not left or time.monotonic() >= until:
                return code, verified, len(seen), len(left)
            if existing is not None:
                for pid in left:
                    if os.waitpid(pid, os.WNOHANG) == (0, 0):
                        with contextlib.suppress(ProcessLookupError):
                            os.kill(pid, signal.SIGKILL)
        except OSError, ValueError, AttributeError:
            return code, False, len(seen), 0
        time.sleep(0.01)


class _Output:
    """Pass through bytes immediately, retaining only an unfinished possible match."""

    def __init__(self, source: int, destination: BinaryIO, values: tuple[bytes, ...]):
        self.fd = source
        self.destination = destination
        self.values = values
        self.pending = b""
        self.closed = False
        os.set_blocking(self.fd, False)

    def transfer(self, *, final: bool = False) -> bool:
        try:
            block = os.read(self.fd, 65536)
        except BlockingIOError:
            if not final:
                return True
            block = b""
        if not self.closed:
            data = self.pending + block
            boundary = len(data)
            if block:
                for value in self.values:
                    # Only a suffix beginning with the first byte can span reads.
                    pos = data.find(value[:1], max(0, len(data) - len(value) + 1))
                    while 0 <= pos < boundary:
                        if value.startswith(data[pos:]):
                            boundary = pos
                            break
                        pos = data.find(value[:1], pos + 1)
            # Never split an already complete occurrence across the boundary.
            for value in self.values:
                start = data.rfind(value, 0, boundary + len(value) - 1)
                if start >= 0 and start < boundary < start + len(value):
                    boundary = start
            self.pending = data[boundary:]
            outgoing = data[:boundary]
            for value in self.values:
                outgoing = outgoing.replace(value, b"[private]")
            if outgoing:
                try:
                    try:
                        fd = self.destination.fileno()
                    except OSError:
                        self.destination.write(outgoing)
                        self.destination.flush()
                    else:
                        # Avoid buffering an unwritable suffix on sys.stderr and
                        # changing the process exit during interpreter shutdown.
                        view = memoryview(outgoing)
                        while view:
                            view = view[os.write(fd, view) :]
                except OSError, ValueError:
                    self.closed = True
        return bool(block)


def _wait(
    child: subprocess.Popen[bytes],
    read_fd: int,
    stream: BinaryIO,
    start: float,
    timeout: float,
    stop: list[int],
    outputs: dict[int, _Output],
) -> str:
    with selectors.DefaultSelector() as selector:
        os.set_blocking(read_fd, False)
        selector.register(read_fd, selectors.EVENT_READ)
        for fd in outputs:
            selector.register(fd, selectors.EVENT_READ)
        while True:
            if stop:
                return "cancelled"
            left = timeout - (_elapsed()[0] - start)
            if left <= 0:
                return "timeout"
            if hasattr(os, "waitid"):
                if (
                    os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
                    is not None
                ):
                    return "exit"
            elif child.poll() is not None:
                return "exit"
            for key, _mask in selector.select(min(0.05, left)):
                if key.fd in outputs:
                    if not outputs[key.fd].transfer():
                        selector.unregister(key.fd)
                    continue
                block = os.read(read_fd, 65536)
                if not block:
                    selector.unregister(read_fd)
                else:
                    stream.write(block)


def run_suite(
    argv: tuple[str, ...],
    root: Path,
    *,
    timeout: float,
    collect: bool = False,
    before: Boundary = contextlib.nullcontext,
    checkout: Path | None = None,
    passthrough: tuple[str, ...] = (),
    roots: SourceRoots = SourceRoots(),
    diagnostics: bool = False,
    exit_only: bool = False,
    full_collection: bool = False,
) -> Execution:
    if not math.isfinite(timeout) or timeout <= 0:
        raise HarnessError("check_timeout")
    argv = resolve(argv)
    observed = not exit_only and direct(argv)
    if collect and not observed:
        raise HarnessError("check_command")
    identity = runtime(argv)
    nonce = secrets.token_hex(16)
    with (
        TemporaryDirectory(dir=root.parent if checkout else None) as raw,
        TemporaryFile(dir=root.parent if checkout else None) as frames,
        contextlib.ExitStack() as cleanup,
    ):
        home = Path(raw).resolve()
        env = _env(home)
        supplied = variables(passthrough)
        env.update(supplied)
        env["PATH"] = os.path.dirname(argv[0]) + os.pathsep + env["PATH"]
        read_fd, write_fd = os.pipe()
        cleanup.callback(os.close, read_fd)
        with os.fdopen(write_fd, "wb"):
            if observed:
                # The child needs this pure module only, not the harness environment.
                name = "_local_check_" + nonce
                private = home / "observer"
                private.mkdir(mode=0o700)
                shutil.copyfile(events.__file__, private / (name + ".py"))
                env.update(
                    # Keep project paths out of interpreter startup. Only this
                    # randomly named observer can be found before the standard library.
                    PYTHONPATH=str(private),
                    HARNESS_CHECKOUT=str(checkout) if checkout else "",
                    HARNESS_SOURCES=json.dumps(asdict(roots)),
                    HARNESS_EVENTS_NONCE=nonce,
                    HARNESS_EVENTS_FD=str(write_fd),
                )
                for key in ("PYTEST_ADDOPTS", "PYTEST_DISABLE_PLUGIN_AUTOLOAD"):
                    if key in os.environ:
                        env[key] = os.environ[key]
                argv = (
                    *argv,
                    "-p",
                    name,
                    "-o",
                    "cache_dir=" + str(home / "cache"),
                    "--rootdir=.",
                    "--confcutdir=.",
                )
                if collect:
                    if full_collection:
                        env["HARNESS_FULL_COLLECTION"] = "1"
                    argv = (*argv, "--collect-only")
            stop = cleanup.enter_context(_signals())
            prior = cleanup.enter_context(_ownership())
            attached = (
                terminal.person_present()
                and sys.stdout.isatty()
                and sys.stderr.isatty()
            )
            output: int | None = subprocess.DEVNULL
            if diagnostics:
                if observed:
                    output = (
                        None
                        if attached
                        else (subprocess.DEVNULL if collect else subprocess.PIPE)
                    )
                elif attached and not passthrough:
                    output = None
            outputs: dict[int, _Output] = {}
            child: subprocess.Popen[bytes] | None = None
            exited = False
            termination: tuple[int, bool, int, int] | None = None
            try:
                with before():
                    if stop:
                        raise KeyboardInterrupt
                    start, supported = _elapsed()
                    mono = time.monotonic()
                    when = clock.read_ns()
                    child = subprocess.Popen(
                        argv,
                        cwd=root,
                        env=env,
                        stdin=subprocess.DEVNULL,
                        stdout=output,
                        stderr=output,
                        start_new_session=True,
                        pass_fds=(write_fd,) if observed else (),
                    )
                values = tuple(
                    sorted(
                        {os.fsencode(v) for v in supplied.values() if len(v) >= 5},
                        key=len,
                        reverse=True,
                    )
                )
                for pipe, destination in (
                    (child.stdout, sys.stdout),
                    (child.stderr, sys.stderr),
                ):
                    if pipe is not None:
                        cleanup.callback(pipe.close)
                        target = getattr(destination, "buffer", None)
                        if target is None:
                            target = cleanup.enter_context(open(os.devnull, "wb"))
                        outputs[pipe.fileno()] = _Output(pipe.fileno(), target, values)
                cause = _wait(child, read_fd, frames, start, timeout, stop, outputs)
                exited = cause == "exit" and child.returncode is None
            finally:
                if child is not None:
                    termination = _reap(child, prior, exited=exited)
                    for sink in outputs.values():
                        while sink.transfer(final=True):
                            pass
        if termination is None:
            raise HarnessError("check_start")
        code, clean, left_count, remaining = termination
        end, current = _elapsed()
        finished = clock.read_ns()
        gap = None
        if (
            not supported
            or not current
            or finished < when
            or abs((end - start) - (finished - when) / 1e9) > 1
            or abs((end - start) - (time.monotonic() - mono)) > 1
        ):
            gap = "check_clock"
        if cause == "exit" and code < 0:
            cause = "signal"
        status = (
            124
            if cause == "timeout"
            else 128 + stop[0]
            if stop
            else 128 - code
            if code < 0
            else code
        )
        report = None
        if observed:
            with contextlib.suppress(BlockingIOError):
                while block := os.read(read_fd, 65536):
                    frames.write(block)
            empty = frames.tell() == 0
            frames.seek(0)
            try:
                report = events.read(frames, nonce, collect=collect)
                if report.exit != code:
                    gap = "check_exit"
                if report.changed_plugins:
                    gap = "check_changed_plugins"
                if report.outside_call:
                    gap = "check_outside_call"
                if report.working:
                    gap = "check_working_import"
                elif report.missing_source:
                    gap = "check_unmapped_install"
                elif report.external is not None:
                    gap = "check_external_import"
                elif not report.copied and report.attempts:
                    gap = "check_unobserved_import"
            except events.Unsupported as exc:
                gap = exc.code
            except ValueError, TypeError, KeyError, IndexError, UnicodeError:
                gap = "check_startup" if empty else "check_incomplete"
        return Execution(
            clock.utc_stamp(when),
            clock.utc_stamp(finished),
            code,
            status,
            cause,
            clean,
            identity,
            report,
            gap,
            left_count,
            remaining,
        )
