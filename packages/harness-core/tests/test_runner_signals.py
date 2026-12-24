"""Signal verification only after a worker and its descendant are running."""

import fcntl
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from harness_core.processes import finish_group


@pytest.mark.parametrize("signum", [signal.SIGHUP, signal.SIGINT, signal.SIGTERM])
def test_tool_preserves_ignored_signals(tmp_path: Path, signum: signal.Signals) -> None:
    from harness_core.verify import _run_step  # pyright: ignore[reportPrivateUsage]

    # Signal our own caller only once its tool has started.
    tool = (
        f"import os\nassert os.getppid() == {os.getpid()}\n"
        f"os.kill({os.getpid()}, {signum.value})\nprint('finished')"
    )
    previous = signal.signal(signum, signal.SIG_IGN)
    try:
        cmd = [sys.executable, "-IS", "-c", tool]
        result = _run_step("pyright", tmp_path, tmp_path, cmd, timeout=15)
        assert result.ok and result.output == "finished"
        assert signal.getsignal(signum) is signal.SIG_IGN
    finally:
        signal.signal(signum, previous)


@pytest.mark.parametrize("runner", ["pytest", "node", "pyright"])
@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT, signal.SIGHUP])
def test_parent_waits_for_tool_group(
    tmp_path: Path, runner: str, signum: signal.Signals
) -> None:
    repo = tmp_path / "project"
    repo.mkdir()
    lock = repo / "lock"
    ready = repo / "ready"
    # The lock is observable without relying on process listings or PID reuse.
    child = (
        "import fcntl, os, time\n"
        "with open('lock','w') as stream:\n"
        "    fcntl.flock(stream,fcntl.LOCK_EX)\n"
        "    with open('ready','w') as state: state.write(str(os.getpgrp()))\n"
        "    time.sleep(60)\n"
    )
    if runner == "pytest":
        (repo / ".venv").symlink_to(sys.prefix, target_is_directory=True)
        (repo / "pytest.ini").touch()
        test = repo / "test_signal.py"
        test.write_text(
            "import subprocess\nimport sys\n\n\n"
            "def test_worker():\n"
            f"    subprocess.run([sys.executable, '-c', {child!r}], timeout=55)\n"
        )
    elif runner == "node":
        (repo / "package.json").write_text(
            json.dumps({"scripts": {"test": "node --test"}})
        )
        test = repo / "signal.test.mjs"
        test.write_text(
            "import test from 'node:test';import {spawnSync} from 'node:child_process';"
            f"test('worker',()=>spawnSync({json.dumps(sys.executable)},['-c',{json.dumps(child)}],{{timeout:55000}}));"
        )
    else:
        test = repo / "pyright.py"
        test.write_text(
            "import subprocess, sys\n"
            f"subprocess.run([sys.executable, '-c', {child!r}], timeout=55)\n"
        )
    if runner == "pyright":
        cli = [
            sys.executable,
            "-c",
            "import sys\nfrom pathlib import Path\nfrom harness_core.verify import _run_step\n"
            "_run_step('pyright', Path.cwd(), Path.cwd(), sys.argv[1:], timeout=45)",
            sys.executable,
            test.name,
        ]
    else:
        cli = [
            sys.executable,
            "-c",
            "import harness_cli; raise SystemExit(harness_cli.main())",
            "verify",
            "--workspace",
            str(repo),
            "--no-cache",
            test.name,
        ]
    with subprocess.Popen(
        cli, cwd=repo, env={**os.environ, "HOME": str(tmp_path)}, start_new_session=True
    ) as proc:
        group = None
        try:
            deadline = time.monotonic() + 35
            while not ready.exists() or not ready.stat().st_size:
                assert proc.poll() is None and time.monotonic() < deadline
                time.sleep(0.02)
            group = int(ready.read_text())
            assert group != os.getpgrp() and group != proc.pid
            proc.send_signal(signum)
            assert proc.wait(timeout=10) in (-signum, 128 + signum)
            with lock.open() as stream:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with pytest.raises(ProcessLookupError):
                os.killpg(group, 0)
            group = None
        finally:
            if group is not None:
                try:
                    os.killpg(group, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            if proc.poll() is None:
                finish_group(proc)
