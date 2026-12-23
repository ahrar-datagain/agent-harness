"""What every nightly run of the harness needs from systemd: values and folders for a unit file, and the user's manager.

Each run writes, checks and removes its own two files. Nothing here knows one of them."""

import os
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Final, Literal

from harness_core import paths
from harness_core.errors import HarnessError

__all__ = [
    "asks",
    "environment",
    "folder",
    "lasting",
    "places",
    "quoted",
    "systemctl",
]

# Folders that a program looks for under another name, with the place it takes by itself.
_PASSED_ON: Final = {
    "CLAUDE_CONFIG_DIR": ".claude",
    "CODEX_HOME": ".codex",
    "T3CODE_HOME": ".t3",
    "XDG_CONFIG_HOME": ".config",
    "XDG_DATA_HOME": ".local/share",
    "XDG_STATE_HOME": ".local/state",
}


def quoted(value: str) -> str:
    """One value for a unit file."""
    for old, new in (("\\", "\\\\"), ('"', '\\"'), ("%", "%%")):
        value = value.replace(old, new)
    return f'"{value}"'


def environment() -> str:
    """The lines for a service that looks where this session looks: the search path, and every folder that is not in its
    usual place."""
    home = paths.resolve().home
    env = {"PATH": f"{home / '.local/bin'}:/usr/local/bin:/usr/bin:/bin"}
    env |= {
        name: value
        for name, usual in _PASSED_ON.items()
        if (value := os.environ.get(name)) and Path(value) != home / usual
    }
    return "".join(f"Environment={quoted(f'{k}={v}')}\n" for k, v in env.items())


def folder() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(paths.resolve().home / ".config")
    return Path(base) / "systemd" / "user"


def systemctl(*argv: str, check: bool = True) -> str:
    env = {**os.environ}
    env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    try:
        done = subprocess.run(
            ["systemctl", "--user", *argv],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=60,
        )
    except OSError, subprocess.SubprocessError:
        raise HarnessError("no_scheduler") from None
    if check and done.returncode:
        raise HarnessError("no_scheduler", detail={"step": argv[0]})
    return done.stdout


def asks(what: Literal["enabled", "active"], unit: str) -> str:
    """What the manager says of a unit. Empty if it did not answer."""
    return systemctl(f"is-{what}", unit, check=False).strip()


def lasting(files: Mapping[str, str]) -> dict[str, list[str]]:
    """Without the lines about the terminal in which they were written."""
    return {
        name: [x for x in text.splitlines() if not x.startswith("Environment=")]
        for name, text in files.items()
    }


def places(files: Mapping[str, str]) -> dict[str, list[str]]:
    """Where each service looks, if it is not the usual place. The search path does not count."""
    return {
        name: sorted(
            x
            for x in text.splitlines()
            if x.startswith("Environment=") and not x.startswith('Environment="PATH=')
        )
        for name, text in files.items()
    }
