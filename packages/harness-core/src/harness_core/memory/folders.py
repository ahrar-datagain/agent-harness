"""Look into a folder of notes without ever following a link.

What the harness reads of a store it reaches from the folder's own open handle, one name at a time. A folder or a file
that somebody puts in place of another while a command runs is then not found. It never leads elsewhere.
"""

import contextlib
import hashlib
import os
import stat
from collections.abc import Generator
from dataclasses import dataclass
from functools import cached_property
from typing import Final

from harness_core import _directories, files
from harness_core.errors import HarnessError
from harness_core.memory.stores import Store

AREA: Final = ".harness"
"""The harness's own corner of a folder of notes. Nothing in it is a note, and nothing in it is ever deleted."""

type Signature = tuple[int, int, int, int]


@dataclass(frozen=True)
class File:
    data: bytes
    info: os.stat_result
    whole: bool
    """``data`` is all of it. Of a file over the size limit only the first bytes are read."""

    @cached_property
    def sha(self) -> str:
        """What the file says. Of one that was read in part, its size counts too, so that an edit further on is seen."""
        size = b"" if self.whole else b"\0" + str(self.info.st_size).encode()
        return sha256(self.data + size)


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def signature(info: os.stat_result) -> Signature:
    """What changes with every save. The change time is there because a program can set the other time back."""
    return info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_ino


@contextlib.contextmanager
def opened(store: Store) -> Generator[int]:
    with files.open_dir_below(store.folder, base=store.base or store.folder) as top:
        if top is None:
            raise HarnessError("memory_folder_gone")
        yield top


@contextlib.contextmanager
def below(top: int, rel: str) -> Generator[int | None]:
    """The folder ``rel`` in an open store. ``None`` when it is not there, or is no plain folder of this user. One that
    may not be opened raises ``PermissionError``."""
    if not rel:
        yield top
        return
    with contextlib.ExitStack() as stack:
        inside = None
        try:
            inside = stack.enter_context(
                _directories.steps(top, rel.split("/"), owner="user", missing="none")
            )
        except _directories.Refused as refusal:
            if isinstance(refusal.error, PermissionError):
                raise refusal.error from None
        yield inside


@contextlib.contextmanager
def corner(top: int, *names: str) -> Generator[int]:
    """The harness's own folder in an open store, or one below it. It is made where it is missing."""
    rel = AREA
    for name in ("", *names):
        rel = f"{rel}/{name}" if name else rel
        above, _, last = rel.rpartition("/")
        with below(top, above) as where:
            if where is not None:
                with contextlib.suppress(FileExistsError):
                    os.mkdir(last, files.DIR_MODE, dir_fd=where)
    with below(top, rel) as where:
        if where is None:
            raise HarnessError("memory_corner_unusable")
        yield where


def read(top: int, rel: str, *, most: int, head: int = 0) -> File | None:
    """A plain file as it stands. ``None`` when it is not there, is not a plain file, or changed while it was read. Over
    ``most`` bytes only the first ``head`` are read. One that may not be opened raises ``PermissionError``."""
    folder, _, name = rel.rpartition("/")
    with below(top, folder) as inside:
        if inside is None:
            return None
        try:
            fd = os.open(
                name,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK,
                dir_fd=inside,
            )
        except PermissionError:
            raise
        except OSError:
            return None
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode):
            return None
        whole = before.st_size <= most
        wanted = before.st_size if whole else min(head, before.st_size)
        data = read_upto(fd, wanted)
        after = os.fstat(fd)
    finally:
        os.close(fd)
    if signature(before) != signature(after) or len(data) != wanted:
        return None
    return File(data, before, whole)


def read_upto(fd: int, size: int) -> bytes:
    parts: list[bytes] = []
    while size > 0 and (chunk := os.read(fd, min(size, 1 << 20))):
        parts.append(chunk)
        size -= len(chunk)
    return b"".join(parts)
