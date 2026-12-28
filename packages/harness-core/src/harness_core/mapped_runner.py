"""Observe real test progress separately from noisy or buffered command output."""

import json
import os
import re
import selectors
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any, Literal, NotRequired, TypedDict

from harness_core.processes import finish_group

# Per-file summaries are a capability floor. The matrix is coverage, not an allowlist.
NODE_SUMMARY_FLOOR = (22, 10, 0)
NODE_CI_LINES = (22, 24, 26)
NODE_REPORTER = Path(__file__).with_name("_verify_plugins") / "node_progress.mjs"


type Status = Literal["passed", "failed", "timeout", "unverified", "unavailable_runner"]


class ExecutionAttempt(TypedDict):
    status: Status
    duration_ms: float
    stream_complete: bool
    complete: bool
    observed_indexes: NotRequired[list[int]]


class Execution(TypedDict):
    schema: Literal[1]
    selected_count: int
    selected: NotRequired[list[str]]
    attempts: list[ExecutionAttempt]


@dataclass(frozen=True)
class StepResult:
    name: str
    repo: str
    status: Status
    duration_ms: float
    command: list[str]
    output: str
    phase: str = ""
    active_file: str = ""
    idle_seconds: float | None = None
    plan_hash: str = ""
    runtime: str = ""
    execution: Execution | None = None

    @property
    def ok(self) -> bool:
        return self.status == "passed"

    def with_execution(
        self,
        tests: list[str],
        executed: set[str] | None = None,
        *,
        stream_complete: bool = False,
    ) -> StepResult:
        """Only positive events for this selection count, even on a failed run."""
        observed = executed or set()
        attempt: ExecutionAttempt = {
            "status": self.status,
            "duration_ms": self.duration_ms,
            "stream_complete": stream_complete,
            "complete": bool(tests) and all(path in observed for path in tests),
        }
        if not attempt["complete"]:
            attempt["observed_indexes"] = [
                i for i, path in enumerate(tests) if path in observed
            ]
        evidence: Execution = {
            "schema": 1,
            "selected_count": len(tests),
            "attempts": [attempt],
        }
        # A mapped command already ends with -- and the complete selection.
        # A missing command or failed Node version probe has no such tail.
        if executed is None:
            evidence["selected"] = tests
        return replace(self, execution=evidence)

    def after_retry(self, first: StepResult) -> StepResult:
        """Both attempts use the same immutable plan and selection order."""
        if first.execution is None or self.execution is None:
            return self
        execution: Execution = {
            **self.execution,
            "attempts": first.execution["attempts"] + self.execution["attempts"],
        }
        return replace(self, execution=execution)

    def to_dict(self) -> dict[str, Any]:
        row = {**asdict(self), "ok": self.ok}
        if self.execution is None:
            row.pop("execution")
        if self.name in {"pyright", "eslint", "oxlint"}:
            # Imports, project config and plugins are not captured by a pair of source files.
            row["comparison"] = "not compared"
        return row


@dataclass
class _Progress:
    termination: int = 0
    phase: str = "startup"
    file: str = ""
    last: float = field(default_factory=time.monotonic)
    warned: bool = False
    executed: set[str] = field(default_factory=set[str])
    pending: bytes = b""
    workers: dict[str, float] = field(default_factory=dict[str, float])

    def consume(self, block: bytes) -> None:
        *frames, self.pending = (self.pending + block).split(b"\n")
        if len(self.pending) > 65536:
            raise ValueError("Invalid progress frame")
        for frame in frames:
            phase, path = json.loads(frame)
            if not isinstance(path, str) or phase not in (
                "collection",
                "collect",
                "scan",
                "worker",
                "worker_done",
                "setup",
                "call",
                "executed",
                "teardown",
                "finished",
            ):
                raise ValueError("Invalid progress event")
            if phase == "executed":
                self.executed.add(path)
            if phase == "worker_done":
                self.workers.pop(path, None)
            elif phase == "worker" or path in self.workers:
                # The oldest worker owns the deadline. Progress on another
                # file cannot keep a stalled worker alive.
                self.workers.pop(path, None)
                self.workers[path] = time.monotonic()
            if self.workers:
                oldest = next(iter(self.workers))
                if self.last != self.workers[oldest]:
                    self.phase, self.file = "worker", oldest
                    self.last = self.workers[oldest]
                    self.warned = False
            elif phase == "scan" or (phase, path) != (self.phase, self.file):
                self.phase, self.file = phase, path
                self.last = time.monotonic()
                self.warned = False


@contextmanager
def _defer_termination(progress: _Progress) -> Generator[None]:
    """Never interrupt Popen between creating the session and returning its PID."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    def request(signum: int, _frame: object) -> None:
        progress.termination = progress.termination or signum

    previous = {
        sig: signal.signal(sig, request)
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
        if signal.getsignal(sig) != signal.SIG_IGN
    }
    try:
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
        if progress.termination:
            signal.raise_signal(progress.termination)
            raise SystemExit(128 + progress.termination)


def _finish(child: subprocess.Popen[Any], progress: _Progress) -> None:
    finish_group(child)
    if not progress.termination:
        return
    # Killing the leader and waiting on it need not wait for a grandchild.
    # After reaping the leader only observe the old group, never signal it again.
    deadline = time.monotonic() + 5
    while True:
        try:
            os.killpg(child.pid, 0)
        except ProcessLookupError:
            return
        if time.monotonic() >= deadline:
            raise TimeoutError("Tool process group did not exit")
        time.sleep(0.01)


def run_tool(cmd: list[str], repo: Path, timeout: int) -> tuple[bool, str, str]:
    """Keep the caller's signal pending until the tool and its children are gone."""
    progress = _Progress()
    with (
        _defer_termination(progress),
        subprocess.Popen(
            cmd,
            cwd=repo,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        ) as child,
    ):
        try:
            deadline = time.monotonic() + timeout
            while not progress.termination:
                # Retry the same pipes, keeping one deadline and checking for signals.
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                try:
                    out, err = child.communicate(timeout=min(left, 0.25))
                except subprocess.TimeoutExpired:
                    continue
                return child.returncode == 0, out, err
            raise subprocess.TimeoutExpired(cmd, timeout)
        finally:
            _finish(child, progress)


def _monitor(
    child: subprocess.Popen[bytes],
    reader: int,
    repo: str,
    idle: float,
    progress: _Progress,
    output: bytearray,
) -> bool:
    """Return whether the job timed out. Keep draining both pipes until exit."""
    assert child.stdout is not None
    with selectors.DefaultSelector() as selector:
        selector.register(reader, selectors.EVENT_READ)
        selector.register(child.stdout, selectors.EVENT_READ)
        while True:
            if progress.termination:
                return False
            quiet = time.monotonic() - progress.last
            if not progress.warned and quiet >= 0.8 * idle:
                print(
                    f"verify: {repo} reached 80% of {idle:g}s idle limit "
                    f"during {progress.phase} {progress.file}",
                    file=sys.stderr,
                    flush=True,
                )
                progress.warned = True
            if quiet >= idle:
                return True
            # Hold the leader PID until group cleanup, even if a descendant
            # keeps a pipe open after the test runner has exited.
            exited = (
                os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
                is not None
                if hasattr(os, "waitid")
                else child.poll() is not None
            )
            events = selector.select(0 if exited else min(0.05, idle - quiet))
            if exited and not events:
                return False
            for key, _ in events:
                block = os.read(key.fd, 65536)
                if not block:
                    selector.unregister(key.fd)
                elif key.fd == reader:
                    progress.consume(block)
                else:
                    output.extend(block)
                    del output[:-3000]


def project_env(repo: Path, executable: str = "") -> dict[str, str]:
    """Remove inherited import roots and prefer this checkout's own tools."""
    env = os.environ.copy()
    foreign = {Path(sys.prefix) / "bin"}
    if active := env.pop("VIRTUAL_ENV", None):
        foreign.add(Path(active) / "bin")
    for key in (
        "PYTHONPATH",
        "PYTHONHOME",
        "PYTEST_ADDOPTS",
        "PYTEST_PLUGINS",
        "NODE_PATH",
        "NODE_OPTIONS",
        "UV_PROJECT_ENVIRONMENT",
        "UV_PROJECT",
    ):
        env.pop(key, None)
    local = [repo / "node_modules/.bin"]
    if executable and Path(executable).name.startswith(("python", "pytest")):
        binary = Path(executable).parent
        local.insert(0, binary)
        if (binary.parent / "pyvenv.cfg").is_file():
            env["VIRTUAL_ENV"] = str(binary.parent)
    host = [
        Path(p)
        for p in os.get_exec_path()
        if Path(p).is_absolute() and Path(p) not in foreign
    ]
    env["PATH"] = os.pathsep.join(map(str, (*local, *host)))
    return env


def run_pytest(
    repo: Path,
    label: str,
    command: list[str],
    tests: list[str],
    idle: float,
) -> StepResult:
    env = project_env(repo, command[0])
    for key in ("PYTHONOPTIMIZE", "PYTHONWARNINGS", "PYTEST_DISABLE_PLUGIN_AUTOLOAD"):
        env.pop(key, None)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    plugin_dir = str(Path(__file__).with_name("_verify_plugins"))
    env["PYTHONPATH"] = plugin_dir
    cmd = [*command, "-p", "harness_mapped_pytest", "-q", "--", *tests]

    return _run("pytest-mapped", repo, label, cmd, tests, idle, env)


def run_node(
    repo: Path, label: str, command: list[str], tests: list[str], idle: float
) -> StepResult:
    cmd = [
        *command,
        "--test-reporter=spec",
        "--test-reporter-destination=stdout",
        f"--test-reporter={NODE_REPORTER.as_uri()}",
        "--test-reporter-destination=stderr",
        "--",
        *tests,
    ]
    env = project_env(repo)
    # Check the selected executable, which can differ between sibling projects.
    probe = _run(
        "node-version", repo, label, [command[0], "--version"], [], idle, env.copy()
    )
    if not probe.ok:
        return replace(
            probe, name="node-test", runtime=f"Node unavailable at {command[0]}"
        ).with_execution(tests)
    version = re.fullmatch(r"v(\d+)\.(\d+)\.(\d+)", probe.output)
    found = probe.output if version else "unknown version"
    runtime = f"Node {found} at {command[0]}"
    numbers = tuple(map(int, version.groups())) if version else (0, 0, 0)
    if numbers < NODE_SUMMARY_FLOOR:
        return replace(
            probe,
            name="node-test",
            status="unverified",
            runtime=runtime,
            output=f"Found {runtime}. Mapped tests need Node {'.'.join(map(str, NODE_SUMMARY_FLOOR))} or later.",
        ).with_execution(tests)
    if numbers[0] not in NODE_CI_LINES:
        runtime += " (outside CI matrix)"
    inline_flags = {"--test-isolation=none", "--experimental-test-isolation=none"}
    env["HARNESS_NODE_INLINE"] = "1" if inline_flags.intersection(command) else "0"
    if numbers[0] == 22:
        cmd = [
            "--experimental-test-isolation=none"
            if item == "--test-isolation=none"
            else item
            for item in cmd
        ]
    result = _run("node-test", repo, label, cmd, tests, idle, env)
    return replace(
        result,
        runtime=runtime,
        duration_ms=round(result.duration_ms + probe.duration_ms, 1),
    )


def _run(
    name: str,
    repo: Path,
    label: str,
    cmd: list[str],
    tests: list[str],
    idle: float,
    env: dict[str, str],
) -> StepResult:
    """Run one batch in a private process group with an inherited event pipe."""
    started = time.monotonic()
    progress = _Progress()
    output = bytearray()

    stream_complete = False

    def result(status: Status, message: str = "") -> StepResult:
        step = StepResult(
            name,
            label,
            status,
            round((time.monotonic() - started) * 1000, 1),
            cmd,
            message or output.decode(errors="replace").strip(),
            progress.phase,
            progress.file,
            idle,
        )
        if name == "node-version":
            return step
        return step.with_execution(
            tests, progress.executed, stream_complete=stream_complete
        )

    reader, writer = os.pipe()
    with (
        _defer_termination(progress),
        os.fdopen(reader, "rb") as events,
        os.fdopen(writer, "wb") as channel,
    ):
        env["HARNESS_PROGRESS_FD"] = str(writer)
        try:
            child = subprocess.Popen(
                cmd,
                cwd=repo,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                pass_fds=(writer,),
                start_new_session=True,
            )
        except OSError as exc:
            return result(
                "unavailable_runner",
                f"Could not start test runner: {type(exc).__name__}",
            )
        with child:
            try:
                channel.close()
                timed_out = _monitor(
                    child, events.fileno(), label, idle, progress, output
                )
            except ValueError, TypeError:
                return result("unverified", "Invalid test progress report.")
            finally:
                _finish(child, progress)
    if timed_out:
        return result(
            "timeout",
            f"No progress for {idle:g}s during {progress.phase} {progress.file}".rstrip(),
        )
    if name == "node-version":
        return result("unavailable_runner" if child.returncode else "passed")
    if progress.phase != "finished" or progress.pending:
        return result(
            "unverified",
            "Runner did not report completion.\n" + output.decode(errors="replace"),
        )
    stream_complete = True
    # Pytest exits 5 when the entire selection is empty after filtering.
    if child.returncode and not (name == "pytest-mapped" and child.returncode == 5):
        return result("failed")
    missing = set(tests) - progress.executed
    if missing or child.returncode == 5:
        return result(
            "unverified",
            f"No test ran for {min(missing) if missing else tests[0]}: "
            "no cases collected or all cases skipped or deselected. "
            "Check collection and filters, or rerun where the test is enabled. "
            "Use harness verify-changed --no-tests for checks without test proof. "
            "That does not satisfy strict verification.",
        )
    return result("passed")
