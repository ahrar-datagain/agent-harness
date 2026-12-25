"""The service that sees the commits of a person in a shell, where no hook says anything.

It is the same process that a hook starts, only that it stays. It looks every ten seconds, and every three while an agent
works. That costs less than to begin anew once a minute. It ends by itself every ten minutes, and systemd starts it again, so
a new harness comes to something."""

from pathlib import Path
from typing import Final, Literal

from harness_core import paths, user_timer
from harness_core.errors import HarnessError
from harness_core.files import atomic_write
from harness_core.installation import runs_from_installed

UNIT: Final = "harness-commits.service"
_MARK: Final = "# Written by `harness commits service`. A change here is overwritten."


def unit() -> str:
    """It calls the installed program, so an update needs no new file."""
    harness = user_timer.quoted(str(paths.resolve().home / ".local/bin/harness"))
    return (
        f"{_MARK}\n[Unit]\nDescription=Harness: bring every commit to one place\n"
        "StartLimitIntervalSec=0\n\n[Service]\n"
        f"ExecStart={harness} commits stay\n{user_timer.environment()}"
        "Restart=always\nRestartSec=5\n"
        "Nice=19\nIOSchedulingClass=idle\nCPUWeight=1\nMemoryMax=4G\n\n"
        "[Install]\nWantedBy=default.target\n"
    )


def _there() -> str:
    """Our file, if it is there. One of the same name that we did not write is never touched."""
    at = user_timer.folder() / UNIT
    try:
        text = at.read_text()
    except FileNotFoundError:
        return ""
    if not text.startswith(_MARK):
        raise HarnessError("commits_unit_foreign", paths=[at])
    return text


def state() -> Literal["none", "old", "off", "on"]:
    text = _there()
    if not text:
        return "none"
    if user_timer.lasting({UNIT: text}) != user_timer.lasting({UNIT: unit()}):
        return "old"
    active = user_timer.asks("active", UNIT) in ("active", "activating")
    return "on" if active and user_timer.asks("enabled", UNIT) == "enabled" else "off"


def apply() -> None:
    """Write the service and switch it on. Again changes nothing but to bring it up to date."""
    if not runs_from_installed(paths.resolve(), Path(__file__)):
        raise HarnessError("commits_not_installed")
    before = _there()
    # Without a manager for this user nothing is written. The program alone can be there without one.
    user_timer.systemctl("daemon-reload")
    folder = user_timer.folder()
    folder.mkdir(parents=True, exist_ok=True)
    if before != unit():
        atomic_write(folder / UNIT, unit().encode(), mode=0o644)
    user_timer.systemctl("daemon-reload")
    user_timer.systemctl("enable", UNIT)
    # Also if it runs already: what is new in the file holds only from its next start.
    user_timer.systemctl("restart", UNIT)


def remove() -> bool:
    """Switch it off and remove it. Returns whether there was one. The file stays until systemd says that nothing runs."""
    if not _there():
        return False
    user_timer.systemctl("disable", "--now", UNIT, check=False)
    if user_timer.asks("active", UNIT) not in ("inactive", "failed", "unknown"):
        raise HarnessError("commits_service_on")
    # harness: allow-private-unlink This file carries our mark, which was read just before.
    (user_timer.folder() / UNIT).unlink(missing_ok=True)
    user_timer.systemctl("daemon-reload")
    return True
