"""The two ways to wait: until something is true, or for a while on purpose."""

import time
from collections.abc import Callable


def until[T](check: Callable[[], T], limit: float, pause: float = 0.1) -> T:
    """What `check` says as soon as that is something, or its last answer once `limit` seconds are over. It asks often at first, and then
    every `pause` seconds."""
    if pause <= 0:
        raise ValueError("a pause of more than 0 seconds")
    over, step = time.monotonic() + limit, pause / 32
    while not (said := check()) and (left := over - time.monotonic()) > 0:
        time.sleep(min(step, left))
        step = min(2 * step, pause)
    return said


def apart(seconds: float) -> None:
    """For two readings that need a distance, or a second try that needs a break. Nothing comes true meanwhile that `until` could see."""
    time.sleep(seconds)
