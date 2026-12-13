"""Pytest diagnostics must stream without becoming saved evidence."""

import os
import select
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from harness_evidence.run import run_suite


@pytest.mark.parametrize("value", ["", "never-shown", "test", "sensitive-value"])
def test_split_data_and_last_line(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfdbinary: pytest.CaptureFixture[bytes],
    value: str,
) -> None:
    monkeypatch.setenv("EXAMPLE_SETTING", value)
    (tmp_path / "test_output.py").write_text(r"""import os,time
def test_emit():
    os.write(2,b'\x1b[31mtest sensiti')
    time.sleep(.08)
    os.write(2,b've-value\x1b[0m\nlast without newline')
""")
    observed = run_suite(
        (sys.executable, "-m", "pytest", "-s", "-q"),
        tmp_path,
        timeout=12,
        diagnostics=True,
        passthrough=("EXAMPLE_SETTING",) if value else (),
    )
    err = capfdbinary.readouterr().err
    expected = b"\x1b[31mtest sensitive-value\x1b[0m\nlast without newline"
    if value == "sensitive-value":
        expected = expected.replace(value.encode(), b"[private]")
    assert err == expected
    assert (
        observed.status == 0 and observed.report and len(observed.report.attempts) == 1
    )


@pytest.mark.parametrize("close", [False, True])
def test_output_before_a_hang_and_early_reader_close(
    tmp_path: Path, close: bool
) -> None:
    (tmp_path / "test_task.py").write_text("""import time,os
def test_live():
    os.write(2,b'live\\n')
    time.sleep(20)
""")
    command = """import os,sys,pathlib
from harness_evidence.run import run_suite
r=run_suite((sys.executable,"-m","pytest","-q","-s"),pathlib.Path.cwd(),timeout=5,diagnostics=True,passthrough=("EXAMPLE_SETTING",))
sys.exit(r.status)
"""
    proc = subprocess.Popen(
        [sys.executable, "-c", command],
        cwd=tmp_path,
        start_new_session=True,
        env={**os.environ, "EXAMPLE_SETTING": "unprinted-value"},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    assert proc.stderr is not None
    try:
        until = time.monotonic() + 4.5
        if not close:
            assert select.select([proc.stderr], [], [], 4.5)[0]
            assert proc.stderr.readline() == b"live\n"
            assert time.monotonic() < until and proc.poll() is None
        proc.stderr.close()
        assert proc.wait(timeout=10) == 124
    finally:
        proc.stderr.close()
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=5)


@pytest.mark.parametrize("agent", [True, False])
def test_direct_terminal_is_only_for_a_person(tmp_path: Path, agent: bool) -> None:
    import errno

    (tmp_path / "test_issue.py").write_text("""import sys,os
def test_issue():
    print('person-terminal' if sys.stdout.isatty() else 'screened-pipe',os.environ['EXAMPLE_SETTING'])
""")
    raw = "synthetic-setting"
    env = {
        key: value
        for key, value in os.environ.items()
        if key
        not in (
            "AI_AGENT",
            "CLAUDECODE",
            "CLAUDE_CODE_ENTRYPOINT",
            "CODEX_THREAD_ID",
            "CODEX_SHELL",
        )
    }
    env["EXAMPLE_SETTING"] = raw
    if agent:
        env["AI_AGENT"] = "fixture"
    source = """import sys,pathlib
from harness_evidence.run import run_suite
r=run_suite((sys.executable,'-m','pytest','-q','-s'),pathlib.Path.cwd(),timeout=12,passthrough=('EXAMPLE_SETTING',),diagnostics=True)
assert r.code==0 and r.report and len(r.report.attempts)==1
"""
    master, slave = os.openpty()
    proc = subprocess.Popen(
        [sys.executable, "-c", source],
        cwd=tmp_path,
        start_new_session=True,
        env=env,
        stdin=slave,
        stdout=slave,
        stderr=slave,
    )
    os.close(slave)
    data = bytearray()
    try:
        until = time.monotonic() + 25
        while True:
            left = until - time.monotonic()
            assert left > 0 and select.select([master], [], [], left)[0]
            try:
                block = os.read(master, 65536)
            except OSError as exc:
                if exc.errno == errno.EIO:
                    break
                raise
            if not block:
                break
            data.extend(block)
        assert proc.wait(timeout=5) == 0
    finally:
        os.close(master)
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=5)
    if agent:
        assert b"screened-pipe [private]" in data and raw.encode() not in data
    else:
        assert b"person-terminal " + raw.encode() in data
