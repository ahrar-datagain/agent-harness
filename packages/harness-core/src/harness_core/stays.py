"""For a process that stays: whether the harness was exchanged since it began.

It has the code with which it began. After an update it does not know what the new version says, and tells nobody of it. So
whoever stays asks here at each turn, and ends. Whoever comes next begins with the new version."""

import time
from pathlib import Path
from typing import Final

SETTLED_S: Final = 5
"""An update writes many files. Whoever begins in the middle of it would have half of each version."""


def _which() -> tuple[int, int, int, float] | None:
    """This very file, as it lies on the disk. An update writes every file anew, also one that has not changed."""
    try:
        at = Path(__file__).stat()
    except OSError:
        # It is just being exchanged.
        return None
    return at.st_ino, at.st_size, at.st_mtime_ns, at.st_ctime


_BEGAN = _which()


def exchanged() -> bool:
    now = _which()
    if now is None or _BEGAN is None or now[:3] == _BEGAN[:3]:
        return False
    return not 0 <= time.time() - now[3] < SETTLED_S
