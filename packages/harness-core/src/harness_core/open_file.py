"""Read one open file of a folder, as far as it may go along to others.

A file that is in no commit lies there as somebody left it: it can be a link, grow at this moment, or hold what must not go
anywhere. So its name is asked first, then its kind and its size, and only then is it read. What is in it comes last, and
`look` asks that too. Whoever takes a file along in any other way has a second rule."""

import os
import stat
from contextlib import ExitStack
from pathlib import Path
from typing import Final, NamedTuple

from harness_core import _directories, copies_allowed

LINK_ON_THE_WAY: Final = "a link leads to its folder"
UNREAD: Final = "it could not be read"
NO_FILE: Final = "no file with contents, such as a pipe"
INSIDE: Final = "a repository of its own inside this one, and no submodule"


class Raw(NamedTuple):
    """What lies there, before anybody has asked what is in it. Nothing of `data` may be written down or shown yet."""

    mode: str
    """As Git writes it. Empty if no file is there, or a folder has taken its place: what is in that one has names of its
    own."""
    data: bytes = b""
    """Of a link where it leads."""
    why: str = ""
    """Why it stays out. Then nothing was read, or it has grown too large meanwhile."""
    when: float = 0
    """When it was changed."""


class Look(NamedTuple):
    mode: str
    data: bytes
    """What may go along. Empty if the file stays out."""
    said: str
    """One of `copies_allowed.WHOLE`, `copies_allowed.CUT` with what was cut out, or why it stays out."""
    when: float


def read(
    at: Path,
    path: str,
    limit_mb: float,
    *,
    known: bool,
    directory: tuple[int, ...] = (),
) -> Raw:
    """Never follow a link on the way to the file. A linked checkout must still be the directory Git inspected."""
    if path.endswith("/"):
        return Raw(copies_allowed.PART, why=INSIDE)
    # A folder we cannot list may still let us read a known file.
    root = at.absolute().parts[1:]
    relative = Path(path)
    try:
        with ExitStack() as stack:
            parent = _directories.open_folder("/", fd=None, owner="any", search=True)
            stack.callback(os.close, parent)
            for depth, name in enumerate((*root, *relative.parent.parts), 1):
                parent = _directories.open_folder(
                    name, fd=parent, owner="any", search=True
                )
                stack.callback(os.close, parent)
                if (
                    directory
                    and depth == len(root)
                    and _directories.key(os.fstat(parent)) != directory
                ):
                    return Raw("100644", why=UNREAD)
            return _read(parent, relative.name, path, limit_mb, known)
    except _directories.Refused as exc:
        if exc.why in ("missing", "not_folder"):
            return Raw("")
        return Raw("100644", why=LINK_ON_THE_WAY if exc.why == "link" else UNREAD)
    except FileNotFoundError, NotADirectoryError:
        return Raw("")
    except OSError:
        return Raw("100644", why=UNREAD)


def _read(parent: int, name: str, path: str, limit_mb: float, known: bool) -> Raw:
    info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    if stat.S_ISDIR(info.st_mode):
        return Raw("")
    link = stat.S_ISLNK(info.st_mode)
    mode = (
        copies_allowed.LINK if link else "100755" if info.st_mode & 0o100 else "100644"
    )
    out = Raw(mode, when=info.st_mtime)
    if why := copies_allowed.why_not(path, mode, False, known):
        return out._replace(why=why)
    if not link and not stat.S_ISREG(info.st_mode):
        return out._replace(why=NO_FILE)
    if why := copies_allowed.too_large(info.st_size, limit_mb):
        return out._replace(why=why)
    try:
        most = int(limit_mb * 1_000_000) + 1
        data = (
            os.readlink(os.fsencode(name), dir_fd=parent)
            if link
            else _plain(parent, name, most, info)
        )
        after = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if _directories.key(after) != _directories.key(info):
            return out._replace(why=UNREAD)
    except OSError:
        return out._replace(why=UNREAD)
    if why := copies_allowed.too_large(len(data), limit_mb):
        return out._replace(why=why)
    return out._replace(data=data)


def look(at: Path, path: str, limit_mb: float, *, known: bool) -> Look:
    """The same, and then what is in it."""
    raw = read(at, path, limit_mb, known=known)
    if raw.why:
        return Look(raw.mode, b"", raw.why, raw.when)
    data, said = copies_allowed.content(raw.data, copies_allowed.way(path))
    return Look(raw.mode, data, said, raw.when)


def _plain(parent: int, name: str, most: int, expected: os.stat_result) -> bytes:
    """So much of a file and of nothing else, also if somebody puts a link or a pipe in its place at this moment."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    fd = os.open(name, flags, dir_fd=parent)
    with open(fd, "rb") as file:
        info = os.fstat(fd)
        same = _directories.key(info) == _directories.key(expected)
        if not stat.S_ISREG(info.st_mode) or not same:
            raise OSError
        return file.read(most)
