import time
from collections.abc import Callable


def until[T](check: Callable[[], T], limit: float, pause: float = 0.1) -> T:
    if pause <= 0:
        raise ValueError("a pause of more than 0 seconds")
    over, step = time.monotonic() + limit, pause / 32
    while not (said := check()) and (left := over - time.monotonic()) > 0:
        time.sleep(min(step, left))
        step = min(2 * step, pause)
    return said


def apart(seconds: float) -> None:
    time.sleep(seconds)
