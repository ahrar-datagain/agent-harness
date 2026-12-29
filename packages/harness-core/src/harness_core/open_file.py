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
    mode: str
    data: bytes = b""
    why: str = ""
    when: float = 0


def read(
    at: Path,
    path: str,
    limit_mb: float,
    *,
    known: bool,
    directory: tuple[int, ...] = (),
) -> Raw:
    if path.endswith("/"):
        return Raw(copies_allowed.PART, why=INSIDE)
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
                    and _directories.key(os.fstat(parent))[-2:] != directory[-2:]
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


def _plain(parent: int, name: str, most: int, expected: os.stat_result) -> bytes:
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    fd = os.open(name, flags, dir_fd=parent)
    with open(fd, "rb") as file:
        info = os.fstat(fd)
        same = _directories.key(info) == _directories.key(expected)
        if not stat.S_ISREG(info.st_mode) or not same:
            raise OSError
        return file.read(most)
