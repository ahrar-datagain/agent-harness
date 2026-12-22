"""Install into vacant paths exclusively. Exchange every occupied path."""

import ctypes
import errno
import os
import stat
import sys
import tempfile
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from threading import Lock

from harness_core.errors import HarnessError

from . import tree

_CAPABILITIES: dict[tuple[int, str, str | None], bool] = {}
_LOCK = Lock()


def _rename(src: int, name: bytes, dst: int, target: bytes, exchange: bool) -> None:
    # Linux renameat2: RENAME_EXCHANGE=2, RENAME_NOREPLACE=1.
    # Darwin renameatx_np: RENAME_SWAP=2, RENAME_EXCL=4.
    if sys.platform == "linux":
        symbol, exclusive = "renameat2", 1
    elif sys.platform == "darwin":
        symbol, exclusive = "renameatx_np", 4
    else:
        raise OSError(errno.ENOSYS, "rename")
    function = getattr(ctypes.CDLL(None, use_errno=True), symbol, None)
    if function is None:
        raise OSError(errno.ENOSYS, "rename")
    function.argtypes = [
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_uint,
    ]
    function.restype = ctypes.c_int
    ctypes.set_errno(0)
    if function(src, name, dst, target, 2 if exchange else exclusive) != 0:
        raise OSError(ctypes.get_errno(), "rename")


@contextmanager
def _movable(parent: int, name: str) -> Generator[None]:
    """Let the system move a folder that its owner may not write in, and leave its permissions as they were.

    A folder that goes from one folder to another has its own entry for the
    one above it rewritten, and the system asks for the write permission for
    that. A skill copied by hand out of a closed bundle has none.
    """
    try:
        info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        yield
        return
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.geteuid()
        or info.st_mode & stat.S_IWUSR
    ):
        yield
        return
    fd = os.open(name, tree.DIR, dir_fd=parent)
    mode = stat.S_IMODE(info.st_mode)
    try:
        os.fchmod(fd, mode | stat.S_IWUSR)
        yield
    finally:
        os.fchmod(fd, mode)
        os.close(fd)


def move_at(
    src: int, name: str, dst: int, target: str, *, exchange: bool = False
) -> None:
    """Keep both directories pinned through the rename and durability barriers."""
    if os.path.sameopenfile(src, dst):
        _rename(src, os.fsencode(name), dst, os.fsencode(target), exchange)
    else:
        with _movable(src, name), _movable(dst, target):
            _rename(src, os.fsencode(name), dst, os.fsencode(target), exchange)
    os.fsync(dst)
    os.fsync(src)


def _move(stage: Path, destination: Path, *, exchange: bool) -> None:
    with tree.directory(stage.parent) as src, tree.directory(destination.parent) as dst:
        move_at(src, stage.name, dst, destination.name, exchange=exchange)


def exchange_back(stage: Path, dest: Path) -> None:
    """Undo an exchange with an unexpected occupant. Always preserve both names."""
    _move(stage, dest, exchange=True)


def _sample(path: Path, kind: str) -> int:
    if kind == "link":
        path.symlink_to("probe")
    else:
        path.mkdir()
        (path / "probe").touch()
    return path.lstat().st_ino


def _probe(scratch: Path, new: str, old: str | None) -> bool:
    with tempfile.TemporaryDirectory(dir=scratch) as area:
        first, second = Path(area) / "first", Path(area) / "second"
        incoming = _sample(first, new)
        previous = _sample(second, old) if old else None
        try:
            _move(first, second, exchange=old is not None)
            if second.lstat().st_ino != incoming:
                return False
            if old:
                return first.lstat().st_ino == previous
            _sample(first, new)
            try:
                _move(first, second, exchange=False)
            except FileExistsError:
                return second.lstat().st_ino == incoming
            return False
        except OSError as exc:
            if exc.errno in (
                errno.ENOSYS,
                errno.EINVAL,
                errno.EOPNOTSUPP,
                errno.ENOTSUP,
            ):
                return False
            raise


def supported(scratch: Path, new: str, old: str | None) -> bool:
    key = scratch.stat().st_dev, new, old
    with _LOCK:
        if key not in _CAPABILITIES:
            try:
                _CAPABILITIES[key] = _probe(scratch, new, old)
            except OSError:
                raise HarnessError("skill_swap_probe_failed") from None
        return _CAPABILITIES[key]


def require_supported(scratch: Path, new: str, old: str | None) -> None:
    if not supported(scratch, new, old):
        if old == new == "link":
            raise HarnessError("skill_link_upgrade_unsupported")
        raise HarnessError("skill_swap_unsupported")


def publish(stage: Path, destination: Path, new: str, old: str | None) -> None:
    # A resumed transaction can predate the current volume capability probe.
    require_supported(stage.parent, new, old)
    _move(stage, destination, exchange=old is not None)
