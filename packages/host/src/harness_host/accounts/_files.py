"""Small local file helpers (an owner-only append, a non-blocking flock, a bounded tail read).

They stand in for `harness_core.files` until this package depends on harness-core; then they are replaced by it.
"""

import fcntl
import os
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path


class LockBusy(Exception):
    """Another process holds the lock."""


def ensure_private_dir(path: Path) -> None:
    """Make the directory (and missing parents) owner-only, if it does not exist yet."""
    path.mkdir(mode=0o700, parents=True, exist_ok=True)


def append_line(path: Path, line: bytes) -> None:
    """Append one line in a single `write` to an owner-only file (O_APPEND: concurrent appends never overwrite)."""
    if not line.endswith(b"\n") or b"\n" in line[:-1]:
        raise ValueError("one line, ending in a newline")
    fd = os.open(
        path,
        os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW,
        0o600,
    )
    try:
        written = os.write(fd, line)
        if written != len(line):
            raise OSError(f"short write: {written} of {len(line)} bytes")
    finally:
        os.close(fd)


@contextmanager
def exclusive_lock(path: Path) -> Generator[None]:
    """Hold an exclusive flock on `path` (created owner-only, never removed), or raise LockBusy at once."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise LockBusy(str(path.name)) from None
        yield
    finally:
        os.close(fd)


def read_tail(path: Path, max_bytes: int) -> list[bytes]:
    """The whole lines in the last `max_bytes` of a file (the first, possibly cut, line is dropped)."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
    except FileNotFoundError:
        return []
    try:
        size = os.fstat(fd).st_size
        start = max(0, size - max_bytes)
        os.lseek(fd, start, os.SEEK_SET)
        chunks: list[bytes] = []
        remaining = size - start
        while remaining > 0:
            chunk = os.read(fd, min(remaining, 1 << 20))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
    finally:
        os.close(fd)
    lines = b"".join(chunks).split(b"\n")
    if start > 0 and lines:
        lines = lines[1:]
    return [ln for ln in lines if ln]
