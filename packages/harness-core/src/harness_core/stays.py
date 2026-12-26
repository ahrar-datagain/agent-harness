"""For a process that stays: whether the harness was exchanged since it began.

It has the code with which it began. After an update it does not know what the new version says, and tells nobody of it. So
whoever stays asks here at each turn, and ends. Whoever comes next begins with the new version."""

import pkgutil
import time
from importlib import import_module
from pathlib import Path
from typing import Final

SETTLED_S: Final = 5
"""An update writes many files. Whoever begins in the middle of it would have half of each version."""
LOOKS_S: Final = 1
"""How often somebody who waits looks. It is one question to the disk."""
OVER_S: Final = 30
"""An update is over long before that. If it isn't, the files are gone, and nobody can begin with them."""


def load(*packages: str) -> None:
    """Everything of ours, once. A new version takes the place of these files, and a process that has to outlive that would have half
    of each: what it has loaded, and what it loads only when it needs it. What a module reads from a file beside it, it reads here too."""
    for name in packages or ("harness_core",):
        for one in pkgutil.walk_packages(import_module(name).__path__, f"{name}."):
            if not any(part.startswith("_") for part in one.name.split(".")):
                import_module(one.name)


def _which() -> tuple[int, int, int, float] | None:
    """This very file, as it lies on the disk. An update writes every file anew, also one that has not changed."""
    try:
        at = Path(__file__).stat()
    except OSError:
        # It is just being exchanged.
        return None
    return at.st_ino, at.st_size, at.st_mtime_ns, at.st_ctime


_BEGAN = _which()


def touched() -> bool:
    """Whether an update has begun since. It may not be over yet. Whoever began in the middle of one knows no more either."""
    now = _which()
    return now is None or _BEGAN is None or now[:3] != _BEGAN[:3]


def exchanged() -> bool:
    """Whether it is over as well, so that somebody else can begin with the new version."""
    now = _which()
    return bool(now) and touched() and not 0 <= time.time() - now[3] < SETTLED_S


def settles() -> bool:
    """Wait for the end of an update that has begun, before somebody else is started. False if it does not end."""
    until = time.monotonic() + OVER_S
    while touched() and not exchanged():
        if time.monotonic() >= until:
            return False
        time.sleep(LOOKS_S)
    return True


def rests(seconds: float) -> None:
    """Sleep so long, but no longer than until the harness was exchanged."""
    until = time.monotonic() + seconds
    while (left := until - time.monotonic()) > 0 and not exchanged():
        time.sleep(min(left, LOOKS_S))
