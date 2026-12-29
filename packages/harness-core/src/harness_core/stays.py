import pkgutil
import time
from importlib import import_module
from pathlib import Path
from typing import Final

SETTLED_S: Final = 5
LOOKS_S: Final = 1
OVER_S: Final = 30


def load(*packages: str) -> None:
    for name in packages or ("harness_core",):
        for one in pkgutil.walk_packages(import_module(name).__path__, f"{name}."):
            if not any(part.startswith("_") for part in one.name.split(".")):
                import_module(one.name)


def _which() -> tuple[int, int, int, float] | None:
    try:
        at = Path(__file__).stat()
    except OSError:
        return None
    return at.st_ino, at.st_size, at.st_mtime_ns, at.st_ctime


_BEGAN = _which()


def touched() -> bool:
    now = _which()
    return now is None or _BEGAN is None or now[:3] != _BEGAN[:3]


def exchanged() -> bool:
    now = _which()
    return bool(now) and touched() and not 0 <= time.time() - now[3] < SETTLED_S


def settles() -> bool:
    until = time.monotonic() + OVER_S
    while touched() and not exchanged():
        if time.monotonic() >= until:
            return False
        time.sleep(LOOKS_S)
    return True


def rests(seconds: float) -> None:
    until = time.monotonic() + seconds
    while (left := until - time.monotonic()) > 0 and not exchanged():
        time.sleep(min(left, LOOKS_S))
