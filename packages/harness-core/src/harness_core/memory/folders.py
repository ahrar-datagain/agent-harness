"""Look into a folder of notes without ever following a link.

What the harness reads of a folder it reaches from the folder's own open handle, one name at a time. A folder or a file
that somebody puts in place of another while a command runs is then not found. It never leads elsewhere.
"""

import contextlib
import hashlib
import os
import re
import stat
from collections.abc import Callable, Generator
from dataclasses import dataclass, field
from typing import Final

from harness_core import _directories, files
from harness_core.errors import HarnessError
from harness_core.memory import notes
from harness_core.memory.stores import Store

AREA: Final = ".harness"
"""The harness's own corner of a folder of notes. Nothing in it is a note."""
MARKS: Final = "retired"
"""In that corner: one small file for each version of a note that somebody retired by name (`retire`)."""
_MARK: Final = re.compile(r"[0-9a-f]{64}")

type Signature = tuple[int, int, int, int]


@dataclass(frozen=True)
class File:
    data: bytes
    info: os.stat_result
    whole: bool
    """``data`` is all of it. Of a file over the size limit only the first bytes are kept."""
    sha: str
    """The digest of everything in the file, whatever the size limit is."""


@dataclass
class Listing:
    """What is in a folder of notes, by name. Two equal ones, with the reading between them, are one moment."""

    notes: dict[str, Signature] = field(default_factory=dict[str, Signature])
    marks: dict[str, int] = field(default_factory=dict[str, int])
    """When each mark was made, in nanoseconds."""
    index: bool = False
    """There is a hand-kept index file."""
    unopened: int = 0
    """Credential-looking names. These files are never opened."""
    linked: int = 0
    other: int = 0
    unreadable: int = 0
    """Folders that this user may not open."""
    moving: int = 0
    """Names that were gone again before anybody could look."""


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
def marks(top: int) -> Generator[int]:
    """The folder of marks in an open store. It is made where it is missing."""
    for above, name in (("", AREA), (AREA, MARKS)):
        with below(top, above) as where:
            if where is not None:
                with contextlib.suppress(FileExistsError):
                    os.mkdir(name, files.DIR_MODE, dir_fd=where)
    with below(top, f"{AREA}/{MARKS}") as where:
        if where is None:
            raise HarnessError("memory_corner_unusable")
        yield where


def listing(
    top: int, closed: Callable[[str], bool] = notes.credential_named
) -> Listing:
    """Every note and every mark by name, with what changes when it is saved. No file is opened. `closed` says which
    names stay away from every reader."""
    found = Listing()
    pending = [""]
    while pending:
        inside = pending.pop()
        try:
            with below(top, inside) as where:
                if where is None:
                    found.moving += 1
                    continue
                with os.scandir(where) as entries:
                    for entry in entries:
                        rel = f"{inside}/{entry.name}" if inside else entry.name
                        _sort(entry, rel, found, pending, closed)
        except PermissionError:
            found.unreadable += 1
    try:
        with below(top, f"{AREA}/{MARKS}") as where:
            if where is not None:
                with os.scandir(where) as entries:
                    for entry in entries:
                        if _MARK.fullmatch(entry.name):
                            with contextlib.suppress(FileNotFoundError):
                                info = entry.stat(follow_symlinks=False)
                                if stat.S_ISREG(info.st_mode):
                                    found.marks[entry.name] = info.st_mtime_ns
    except PermissionError:
        found.unreadable += 1
    return found


def _sort(
    entry: os.DirEntry[str],
    rel: str,
    found: Listing,
    pending: list[str],
    closed: Callable[[str], bool],
) -> None:
    if entry.name.startswith("."):
        return
    if entry.is_symlink():
        found.linked += 1
    elif entry.is_dir(follow_symlinks=False):
        pending.append(rel)
    elif entry.name == notes.INDEX_NAME:
        found.index = found.index or rel == entry.name
    elif not entry.is_file(follow_symlinks=False) or not entry.name.endswith(".md"):
        found.other += 1
    elif closed(rel):
        found.unopened += 1
    else:
        try:
            found.notes[rel] = signature(entry.stat(follow_symlinks=False))
        except FileNotFoundError:
            found.moving += 1


def read(top: int, rel: str, *, most: int, head: int = 0) -> File | None:
    """A plain file as it stands. ``None`` when it is not there, is not a plain file, or changed while it was read. Of one
    over ``most`` bytes only the first ``head`` are kept. One that may not be opened raises ``PermissionError``."""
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
        kept = before.st_size if whole else min(head, before.st_size)
        digest, parts, left = hashlib.sha256(), list[bytes](), before.st_size
        while left > 0 and (chunk := os.read(fd, min(left, 1 << 20))):
            digest.update(chunk)
            if kept > 0:
                parts.append(chunk[:kept])
                kept -= len(parts[-1])
            left -= len(chunk)
        after = os.fstat(fd)
    finally:
        os.close(fd)
    if left or signature(before) != signature(after):
        return None
    return File(b"".join(parts), before, whole, digest.hexdigest())


WARN_SHARE: Final = 0.8


@dataclass(frozen=True)
class IndexFile:
    bytes: int
    lines: int

    @property
    def share(self) -> float:
        return max(
            self.bytes / notes.INDEX_BUDGET_BYTES, self.lines / notes.INDEX_BUDGET_LINES
        )


def index_file(store: Store) -> IndexFile | None:
    with opened(store) as top:
        try:
            most = store.rules.max_note_bytes
            file = read(top, notes.INDEX_NAME, most=most)
        except OSError:
            return None
    return IndexFile(file.info.st_size, file.data.count(b"\n")) if file else None
