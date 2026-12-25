"""Shared fixtures: subprocesses that are always reaped, and the filesystem type the concurrency proofs ran on."""

import os
import subprocess
import sys
from collections.abc import Generator, Sequence
from pathlib import Path

import pytest

WORKER = Path(__file__).with_name("worker_procs.py")


def filesystem_type(path: Path) -> str:
    """The filesystem type under ``path``: ``stat -f -c %T`` on Linux, the mount table on macOS."""
    if sys.platform.startswith("linux"):
        result = subprocess.run(
            ["stat", "-f", "-c", "%T", str(path)],
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
        return result.stdout.strip()
    result = subprocess.run(
        ["mount"], capture_output=True, text=True, timeout=10, check=True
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


def pytest_itemcollected(item: pytest.Item) -> None:
    """Whoever says on which filesystem something was shown wants to have shown it on one that real files lie on."""
    if "fs_type" in getattr(item, "fixturenames", ()):
        item.add_marker("on_disk")


@pytest.fixture
def fs_type(tmp_path: Path, request: pytest.FixtureRequest) -> str:
    """Record the filesystem of tmp_path in the test output: CI's runner may differ from a dev machine."""
    kind = filesystem_type(tmp_path)
    reporter = request.config.pluginmanager.get_plugin("terminalreporter")
    if reporter is not None:
        reporter.write_line(f"[fs] {request.node.name}: tmp_path filesystem = {kind}")
    return kind


class Procs:
    """Start worker processes; every one still running is killed and reaped when the test ends."""

    def __init__(self) -> None:
        self.started: list[subprocess.Popen[str]] = []

    def start(
        self, *args: str, env: dict[str, str] | None = None
    ) -> subprocess.Popen[str]:
        proc = subprocess.Popen(
            [sys.executable, str(WORKER), *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
            start_new_session=True,
        )
        self.started.append(proc)
        return proc

    def run_all(
        self, commands: Sequence[Sequence[str]], *, timeout: float = 120
    ) -> list[str]:
        """Start every command at once, wait for all, and return their stdout. Any failure fails the test."""
        procs = [self.start(*command) for command in commands]
        outputs: list[str] = []
        for proc in procs:
            out, err = proc.communicate(timeout=timeout)
            assert proc.returncode == 0, err[-2000:]
            outputs.append(out)
        return outputs

    def close(self) -> None:
        for proc in self.started:
            if proc.poll() is None:
                proc.kill()
            proc.communicate(timeout=30)


@pytest.fixture
def procs() -> Generator[Procs]:
    runner = Procs()
    try:
        yield runner
    finally:
        runner.close()
