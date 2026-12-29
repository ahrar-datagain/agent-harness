"""What starts the board every ten minutes: a timer of the user's own systemd. Each run looks and mostly sends nothing."""

from pathlib import Path
from typing import Final, Literal

from harness_core import paths, user_timer
from harness_core.desk import No
from harness_core.files import atomic_write
from harness_core.installation import runs_from_installed

SERVICE: Final = "harness-board.service"
TIMER: Final = "harness-board.timer"
_MARK: Final = "# Written by `harness desk board on`. A change here is overwritten."
_OFF: Final = ("inactive", "failed", "unknown")


def units() -> dict[str, str]:
    """They call the installed program, so an update needs no new files."""
    harness = user_timer.quoted(str(paths.resolve().home / ".local/bin/harness"))
    service = (
        f"{_MARK}\n[Unit]\nDescription=Harness: bring the board up to date\n\n[Service]\nType=oneshot\n"
        f"ExecStart={harness} desk board publish --due\n{user_timer.environment()}"
        # Only the schedulers bfq and mq-deadline support it, a disk with [none] doesn't: https://docs.kernel.org/block/ioprio.html
        "Nice=19\nIOSchedulingClass=idle\nCPUWeight=1\nMemoryMax=1G\nTimeoutStartSec=5min\n"
    )
    timer = (
        f"{_MARK}\n[Unit]\nDescription=Harness: bring the board up to date every ten minutes\n\n"
        "[Timer]\nOnCalendar=*:0/10\nAccuracySec=30s\n\n[Install]\nWantedBy=timers.target\n"
    )
    return {SERVICE: service, TIMER: timer}


def _there() -> dict[str, str]:
    """Our files that are there. One of the same name that we did not write is never touched."""
    found: dict[str, str] = {}
    for name in units():
        at = user_timer.folder() / name
        if not at.exists():
            continue
        text = at.read_text()
        if not text.startswith(_MARK):
            raise No("board_unit_foreign", f"{at} isn't ours, so it stays as it is. Look at it, and move it away if nobody needs it.")  # fmt: skip
        found[name] = text
    return found


def state() -> Literal["none", "old", "off", "on"]:
    there = _there()
    if not there:
        return "none"
    if user_timer.lasting(there) != user_timer.lasting(units()):
        return "old"
    on = user_timer.asks("enabled", TIMER), user_timer.asks("active", TIMER)
    return "on" if on == ("enabled", "active") else "off"


def apply() -> None:
    """Write the timer and switch it on. Again changes nothing but to bring it up to date. Without a manager for this user
    nothing is written."""
    if not runs_from_installed(paths.resolve(), Path(__file__)):
        raise No("board_not_installed", "Only the installed harness switches this on, because the timer calls that one.")  # fmt: skip
    before, folder = _there(), user_timer.folder()
    user_timer.systemctl("daemon-reload")
    folder.mkdir(parents=True, exist_ok=True)
    for name, text in units().items():
        if before.get(name) != text:
            atomic_write(folder / name, text.encode(), mode=0o644)
    user_timer.systemctl("daemon-reload")
    user_timer.systemctl("enable", "--now", TIMER)


def remove() -> bool:
    """Switch it off and remove it. Returns whether there was one. The files stay until systemd says that nothing runs."""
    if not (there := _there()):
        return False
    user_timer.systemctl("disable", "--now", TIMER, check=False)
    if any(user_timer.asks("active", name) not in _OFF for name in (TIMER, SERVICE)):
        raise No("board_timer_on", "The timer or a run of it is still going. Try again in a minute.")  # fmt: skip
    for name in there:
        # harness: allow-private-unlink These two files carry our mark, which was read just before.
        (user_timer.folder() / name).unlink(missing_ok=True)
    user_timer.systemctl("daemon-reload")
    return True
