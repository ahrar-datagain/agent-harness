"""Read-only account inputs. Unlike writable state, these files must never be created or chmodded."""

import os
import stat
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO

from harness_core.files import FILE_MODE


@contextmanager
def open_input(path: Path, *, private: bool = False) -> Generator[BinaryIO]:
    """Validate the opened file before reading any data, even on a concurrent rename."""
    fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_nlink != 1
            or (private and stat.S_IMODE(info.st_mode) != FILE_MODE)
        ):
            raise PermissionError("unsafe account input")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            yield stream
    finally:
        os.close(fd)


def read_input(path: Path, limit: int, *, private: bool = False) -> bytes:
    """Read through the first excess byte so callers can reject oversized input."""
    with open_input(path, private=private) as stream:
        return stream.read(limit + 1)
