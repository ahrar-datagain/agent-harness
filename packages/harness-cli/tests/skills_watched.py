"""`harness skills bundle` and `harness skills inventory`, isolated from the user's home and agents."""

from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

_active: list[tuple[str, list[str]]] = []


@contextmanager
def watched(base: Path) -> Generator[list[str]]:
    seen: list[str] = []
    _active.append((str(base), seen))
    try:
        yield seen
    finally:
        _active.pop()
