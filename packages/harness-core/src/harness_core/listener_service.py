import os
import plistlib
import pwd
import secrets
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Final

from harness_core import listener, paths, processes, user_timer
from harness_core.errors import HarnessError
from harness_core.files import atomic_write
from harness_core.installation import runs_from_installed

UNIT: Final = "harness-listener.service"
LABEL: Final = "agent-harness.listener"
READY_S: Final = 15
_MARK: Final = "# Written by the harness for its listener. A change here is overwritten."


def _program() -> str:
    return str(paths.resolve().home / ".local/bin/harness")


def unit() -> str:
    return (
        f"{_MARK}\n[Unit]\nDescription=Harness: answers the hooks of all agents here\n"
        "StartLimitIntervalSec=0\n\n[Service]\n"
        f"ExecStart={user_timer.quoted(_program())} listener stay\n{user_timer.environment()}"
        "Restart=always\nRestartSec=1\nRestartSteps=5\nRestartMaxDelaySec=30\n"
        "KillMode=process\nLimitNOFILE=65536\n"
        "CPUWeight=1000\nMemoryMax=4G\n\n"
        "[Install]\nWantedBy=default.target\n"
    )


def _agent() -> bytes:
    env = {"PATH": paths.search_path(paths.resolve().home)}
    return plistlib.dumps(
        {
            "Label": LABEL,
            "ProgramArguments": [_program(), "listener", "stay"],
            "EnvironmentVariables": env,
            "RunAtLoad": True,
            "KeepAlive": True,
            "ThrottleInterval": 1,
            "ProcessType": "Interactive",
            "StandardOutPath": "/dev/null",
            "StandardErrorPath": "/dev/null",
        }
    )


def _file() -> Path:
    if sys.platform == "darwin":
        return paths.resolve().home / "Library/LaunchAgents" / f"{LABEL}.plist"
    return user_timer.folder() / UNIT


def _launchctl(*argv: str) -> bool:
    try:
        done = subprocess.run(["launchctl", *argv], stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
    except OSError, subprocess.SubprocessError:
        raise HarnessError("no_scheduler") from None
    return done.returncode == 0


def up(wait_s: float = 0, *, install: bool = False) -> bool:
    config, until = paths.resolve(), time.monotonic() + wait_s
    while True:
        if (at := listener.address(config.state)) and (reply := listener.answers(at)):
            if reply.get("release") == listener.release(config):
                if install:
                    listener.prepare_client(config, at)
                return True
        if time.monotonic() >= until:
            return False
        time.sleep(0.1)


def apply(*, keep_edits: bool = False) -> None:
    if not runs_from_installed(paths.resolve(), Path(__file__)):
        raise HarnessError("listener_not_installed")
    file = _file()
    if keep_edits and os.path.lexists(file) and (file.is_symlink() or not file.is_file()):
        raise HarnessError("listener_settings_edited")
    wanted = _agent() if sys.platform == "darwin" else unit().encode()
    there = file.read_bytes() if file.is_file() else b""
    same = there == wanted or sys.platform != "darwin" and user_timer.lasting({"": there.decode()}) == user_timer.lasting({"": wanted.decode()})
    if keep_edits and not same and file.exists():
        raise HarnessError("listener_settings_edited")
    if same and (at := listener.address(paths.resolve().state)) and listener.answers(at):
        pass
    elif sys.platform == "darwin":
        if not os.path.samefile(paths.resolve().home, pwd.getpwuid(os.getuid()).pw_dir):
            raise HarnessError("no_scheduler")
        file.parent.mkdir(parents=True, exist_ok=True)
        if not same:
            atomic_write(file, wanted, mode=0o644)
        for where in (f"gui/{os.getuid()}", f"user/{os.getuid()}"):
            _launchctl("bootout", f"{where}/{LABEL}")
            if _launchctl("bootstrap", where, str(file)):
                break
        else:
            raise HarnessError("no_scheduler")
    else:
        user_timer.systemctl("daemon-reload")
        file.parent.mkdir(parents=True, exist_ok=True)
        if not same:
            atomic_write(file, wanted, mode=0o644)
        user_timer.systemctl("daemon-reload")
        its = user_timer.systemctl("show", UNIT, "-p", "FragmentPath", "--value").strip()
        if not its or not os.path.samefile(its, file):
            raise HarnessError("no_scheduler")
        user_timer.systemctl("enable", UNIT)
        user_timer.systemctl("restart", UNIT)
    if not up(READY_S, install=True):
        raise HarnessError("listener_silent")


def check(
    repo: Path,
    cmd: list[str],
    memory_mib: int,
    seconds: int,
    stop: threading.Event,
    weight: str = "idle",
    clears: int = 1,
) -> tuple[int, bytes]:
    label = "harness-check-" + secrets.token_hex(12)
    unit = label + ".service"
    env = dict(os.environ)
    env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    launch = [
        "systemd-run",
        "--user",
        "--quiet",
        "--wait",
        "--pipe",
        "--collect",
        "--service-type=exec",
        "--expand-environment=no",
        f"--unit={unit}",
        f"--working-directory={repo}",
        "--setenv=HOME",
        "--setenv=PATH",
        "--property=KillMode=control-group",
        "--property=OOMPolicy=kill",
        f"--property=CPUWeight={weight}",
        "--property=Nice=15",
        "--property=MemorySwapMax=0",
        f"--property=MemoryMax={memory_mib}M",
        f"--property=RuntimeMaxSec={seconds}",
        "--property=TimeoutStartSec=5",
        f"--property=TimeoutStopSec={clears}",
        "--",
        *cmd,
    ]
    until = time.monotonic() + seconds + 7
    with (
        tempfile.TemporaryFile() as out,
        subprocess.Popen(
            launch,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        ) as proc,
    ):
        try:
            while not stop.is_set() and time.monotonic() < until:
                try:
                    code = proc.wait(timeout=0.1)
                except subprocess.TimeoutExpired:
                    continue
                out.seek(0)
                return code, out.read()
            raise TimeoutError
        finally:
            if proc.poll() is None:
                processes.finish_group(proc)
                user_timer.systemctl("stop", unit, check=False)
