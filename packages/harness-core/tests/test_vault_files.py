"""A value in a file is there as long as its command runs, however that ends. All values are invented."""

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from harness_core import actor, creds, paths, vault

VALUE = "File-Invented-661!"
WAITS = "import os, time; print(os.environ['F'], flush=True); time.sleep(60)"


@pytest.fixture
def conf(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> paths.HarnessPaths:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    for key in actor.AGENT_ENVIRONMENT:
        monkeypatch.delenv(key, raising=False)
    conf = paths.resolve()
    key = {"kind": "service-key", "what": "maps", "fields": {"key": VALUE}}
    vault.give(conf, "map", **key)  # pyright: ignore[reportArgumentType]
    creds.put(conf, "old", scope="s", label="l", secret_bytes=VALUE.encode(), backend="openssl-sealed")  # fmt: skip
    return conf


def started(*ours: str) -> tuple[subprocess.Popen[str], Path]:
    """Our command, and the file that the program below it has got."""
    code = "import sys; from harness_cli import main; sys.exit(main(sys.argv[1:]))"
    call = [sys.executable, "-B", "-c", code, *ours, "--", sys.executable, "-c", WAITS]
    env = os.environ | {"PYTHONPATH": ":".join(p for p in sys.path if p)}
    process = subprocess.Popen(
        call, env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
    )
    assert process.stdout
    file = Path(process.stdout.readline().strip())
    assert file.read_text() == VALUE and file.stat().st_mode & 0o077 == 0
    return process, file


def ends(what: str, file: Path) -> None:
    until = time.monotonic() + 5
    while file.exists():
        assert time.monotonic() < until, what
        time.sleep(0.02)


VAULT = ("vault", "run", "map", "--file", "F=key")
CREDS = ("creds", "exec", "old", "--file-env", "F")


@pytest.mark.parametrize("ours", [VAULT, CREDS], ids=["vault", "creds"])
@pytest.mark.parametrize("sign", ["SIGTERM", "SIGINT", "SIGHUP", "SIGKILL"])
def test_the_file_is_gone_however_we_are_ended(
    conf: paths.HarnessPaths, ours: tuple[str, ...], sign: str
) -> None:
    process, file = started(*ours)
    process.send_signal(getattr(signal, sign))
    process.wait(10)
    ends(sign, file)
    assert process.stdout
    process.stdout.close()


def test_what_a_power_cut_leaves_goes_and_what_is_in_use_stays(
    conf: paths.HarnessPaths,
) -> None:
    process, file = started(*VAULT)
    left = file.with_name(".cred-left")
    left.write_text(VALUE)
    fresh = file.with_name(".cred-fresh")
    fresh.write_text(VALUE)
    for one in (file, left):
        os.utime(one, (time.time() - 3600, time.time() - 3600))
    vault.entries(conf)
    assert (file.exists(), left.exists(), fresh.exists()) == (True, False, True)
    process.terminate()
    process.wait(10)
    assert process.stdout
    process.stdout.close()
