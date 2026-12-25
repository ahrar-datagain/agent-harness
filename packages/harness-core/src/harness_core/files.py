"""Private files: owner-only directories and files, one atomic write, one lock, and one locked JSON state file.

- `ensure_private_dir`: a real directory owned by this user, mode 0700. Never follows a symlink.
- `open_private_append`: an ``O_APPEND`` descriptor on a regular 0600 file owned by this user, with one link.
- `atomic_write`: temp file in the same directory, fsync, rename over the target, fsync the directory. The mode given
  is kept exactly. A directory sync failure can occur after publication.
- `exclusive_lock`: ``flock`` on a dedicated lock file that is never renamed or removed, entered through a turnstile so
  the lock is handed on fairly. The kernel releases both when the holder's descriptor closes, including when the holder
  dies, so there is never a stale lock to clean.
- `update_state`: read-modify-write of a small JSON file under `exclusive_lock`, written through `atomic_write`.

Path-based operations report value-free `HarnessError` failures. The descriptor helper `write_all` raises `OSError`.
"""

import contextlib
import copy
import ctypes
import errno
import fcntl
import json
import logging
import os
import random
import re
import secrets
import stat
import sys
import threading
import time
from collections.abc import Callable, Generator
from pathlib import Path
from typing import TYPE_CHECKING, Final, Literal

from harness_core import _directories, fs
from harness_core.clock import SYSTEM, Clock
from harness_core.errors import HarnessError, os_error

if TYPE_CHECKING:
    import sqlite3

__all__ = [
    "DIR_MODE",
    "FILE_MODE",
    "JSON",
    "atomic_write",
    "ensure_private_dir",
    "exclusive_lock",
    "lock_is_held",
    "may_write",
    "open_dir_below",
    "open_private_append",
    "read_bytes",
    "read_state",
    "share_sqlite",
    "shared_lock",
    "sweep_stale_temps",
    "update_state",
    "write_all",
]

type JSON = None | bool | int | float | str | list[JSON] | dict[str, JSON]

DIR_MODE: Final = 0o700
FILE_MODE: Final = 0o600

_CLOEXEC: Final = getattr(os, "O_CLOEXEC", 0)
_NOFOLLOW: Final = getattr(os, "O_NOFOLLOW", 0)
_DIRECTORY: Final = getattr(os, "O_DIRECTORY", 0)
_NONBLOCK: Final = getattr(os, "O_NONBLOCK", 0)
_TEMP_RE: Final = re.compile(r"\..+\.(?:[0-9a-f]{16}|locked)\.tmp")
_LOCK_MAX_DELAY_S: Final = 0.005
_TICK_NS: Final = 10_000_000  # the longest one of a file time that Linux is built with


def _unsafe(path: str | os.PathLike[str], reason: str) -> HarnessError:
    return HarnessError("file_unsafe", paths=[path], detail={"reason": reason})


def _open_dir_nofollow(path: str) -> int:
    return os.open(path, os.O_RDONLY | _DIRECTORY | _NOFOLLOW | _CLOEXEC | _NONBLOCK)


def _hold_dir(path: str, *, create: bool) -> None:
    """Make ``path`` a real 0700 directory owned by us: create it, narrow it, or refuse it."""
    for _ in range(2):
        try:
            fd = _open_dir_nofollow(path)
        except FileNotFoundError:
            if not create:
                raise HarnessError("file_not_found", paths=[path]) from None
            try:
                os.mkdir(path, DIR_MODE)
            except FileExistsError:
                pass
            except OSError as exc:
                raise os_error("file", exc, paths=[path]) from None
            continue
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                raise _unsafe(
                    path, "symlink" if os.path.islink(path) else "not_dir"
                ) from None
            raise os_error("file", exc, paths=[path]) from None
        try:
            info = os.fstat(fd)
            if not stat.S_ISDIR(info.st_mode):
                raise _unsafe(path, "not_dir")
            if info.st_uid != os.geteuid():
                raise _unsafe(path, "owner")
            mode = stat.S_IMODE(info.st_mode)
            if mode != DIR_MODE:
                if mode & DIR_MODE != DIR_MODE:
                    # Narrower than 0700 for its owner: someone made it so on purpose. Never reopen it.
                    raise HarnessError(
                        "file_permission_denied",
                        paths=[path],
                        detail={"reason": "mode"},
                    )
                os.fchmod(fd, DIR_MODE)
        except OSError as exc:
            raise os_error("file", exc, paths=[path]) from None
        finally:
            os.close(fd)
        return
    raise HarnessError("file_unsafe", paths=[path], detail={"reason": "race"})


def _create_parent(path: str) -> None:
    """Create a missing directory above the held base with mode 0700; never change an existing one."""
    if os.path.isdir(path):
        return
    parent = os.path.dirname(path)
    if parent and parent != path:
        _create_parent(parent)
    try:
        os.mkdir(path, DIR_MODE)
    except FileExistsError:
        return
    except OSError as exc:
        raise os_error("file", exc, paths=[path]) from None
    try:
        fd = _open_dir_nofollow(path)
        try:
            os.fchmod(fd, DIR_MODE)  # exactly 0700, whatever the umask
        finally:
            os.close(fd)
    except OSError as exc:
        raise os_error("file", exc, paths=[path]) from None


def ensure_private_dir(
    path: str | os.PathLike[str], *, base: str | os.PathLike[str] | None = None
) -> Path:
    """Make ``path`` a real directory owned by this user, mode 0700, and return it.

    Every directory from ``base`` (default: ``path`` itself) down to ``path`` is held to 0700: created so, narrowed
    if it is ours and wider, refused if it is a symlink, not a directory or someone else's (``file_unsafe``), or if
    it is ours but narrower than 0700 (``file_permission_denied``: someone made it read-only). Missing directories
    above ``base`` are created 0700; existing ones are never changed."""
    target = os.path.normpath(os.path.abspath(path))
    top = os.path.normpath(os.path.abspath(base)) if base is not None else target
    if target != top and not target.startswith(top.rstrip(os.sep) + os.sep):
        raise HarnessError(
            "file_path_invalid", paths=[target], detail={"reason": "outside_base"}
        )
    held = [target]
    current = target
    while current != top:
        current = os.path.dirname(current)
        held.append(current)
    above = os.path.dirname(top)
    if above and above != top:
        _create_parent(above)
    for directory in reversed(held):
        _hold_dir(directory, create=True)
    return Path(target)


def _check_regular(
    fd: int, path: str | os.PathLike[str], *, mode: int = FILE_MODE
) -> os.stat_result:
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode):
        raise _unsafe(path, "not_regular")
    if info.st_uid != os.geteuid():
        raise _unsafe(path, "owner")
    if info.st_nlink != 1:
        raise _unsafe(path, "links")
    if stat.S_IMODE(info.st_mode) != mode:
        os.fchmod(fd, mode)
    return info


def open_private_append(path: str | os.PathLike[str]) -> int:
    """An ``O_RDWR | O_APPEND`` descriptor on ``path``, created 0600 if missing. The parent must exist. It is
    readable so the journal can check the last byte before it appends; every write still goes to the end.

    Refuses a symlink, a non-regular file, another user's file and a file with more than one link (``file_unsafe``);
    narrows a wider mode to 0600. The caller closes the descriptor."""
    flags = os.O_RDWR | os.O_APPEND | os.O_CREAT | _CLOEXEC | _NOFOLLOW | _NONBLOCK
    try:
        fd = os.open(path, flags, FILE_MODE)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise _unsafe(path, "symlink") from None
        if exc.errno in (errno.ENXIO, errno.EISDIR):
            raise _unsafe(path, "not_regular") from None
        raise os_error("file", exc, paths=[path]) from None
    try:
        _check_regular(fd, path)
    except HarnessError:
        os.close(fd)
        raise
    except OSError as exc:
        os.close(fd)
        raise os_error("file", exc, paths=[path]) from None
    return fd


def _sync(fd: int) -> None:
    """Flush a file or directory to stable storage. macOS needs ``F_FULLFSYNC``: its ``fsync`` may leave data in the
    drive's cache. A filesystem that refuses ``F_FULLFSYNC`` gets ``fsync``, the strongest it offers."""
    if sys.platform == "darwin":
        full = getattr(fcntl, "F_FULLFSYNC", None)
        reason = "missing"
        if full is not None:
            try:
                fcntl.fcntl(fd, full)
                return
            except OSError as exc:
                if exc.errno not in (errno.ENOTSUP, errno.EINVAL, errno.ENOTTY):
                    raise
                reason = errno.errorcode[exc.errno]
        logging.getLogger(__name__).warning(
            "file_full_sync_unavailable reason=%s fallback=fsync", reason
        )
    os.fsync(fd)


def write_all(fd: int, data: bytes) -> None:
    """Write all bytes to a caller-owned descriptor, retrying short writes.

    A zero-byte write raises OSError(EIO). Other write errors propagate. The
    caller handles locking and closing, since completion can take several writes.
    """
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written == 0:
            raise OSError(errno.EIO, "write made no progress")
        view = view[written:]


def atomic_write(
    path: str | os.PathLike[str],
    data: bytes,
    *,
    mode: int = FILE_MODE,
    durable: bool = True,
    replace: bool = True,
    _temp_name: str | None = None,
) -> bool:
    """Write ``data`` to ``path`` so a reader sees the old file or the new one, never a part.

    A temp file ``.<name>.<16 hex>.tmp`` is created in the same directory with ``mode`` (kept exactly, whatever the
    umask), written, fsynced, renamed over ``path``, and then the directory is fsynced. Every step uses one directory
    descriptor, so a path swapped between steps cannot redirect the write. ``durable=False`` skips both fsyncs (for
    trigger files). ``replace=False`` creates ``path`` only if it does not exist, by an exclusive link, and returns
    ``False`` if it did. On failure, clean up only the temp this call still owns. A failed directory sync
    after publication leaves the new file visible with uncertain durability. Failures are value-free:
    ``file_no_space``, ``file_permission_denied``, ``file_not_found``, ``file_unsafe`` or ``file_io_error``."""
    if mode & ~0o777:
        raise HarnessError("file_mode_invalid")
    target = os.path.abspath(path)
    parent, name = os.path.split(target)
    temp = (
        _temp_name if _temp_name is not None else f".{name}.{secrets.token_hex(8)}.tmp"
    )
    try:
        dfd = _directories.open_folder(parent, fd=None, owner="any", search=False)
    except _directories.Refused as refusal:
        if refusal.why == "link":
            raise _unsafe(parent, "symlink") from None
        if refusal.error is None:
            raise HarnessError("file_path_invalid", paths=[parent]) from None
        raise os_error("file", refusal.error, paths=[parent]) from None
    fd = -1
    created = True
    folder = fs.SafeDir(Path(parent), dfd)
    identity: os.stat_result | None = None
    try:
        if _temp_name is not None:
            if old := folder.info(temp):
                folder.remove_file(temp, old)
        fd = os.open(
            temp,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | _CLOEXEC | _NOFOLLOW,
            mode,
            dir_fd=dfd,
        )
        identity = os.fstat(fd)
        os.fchmod(fd, mode)
        write_all(fd, data)
        if durable:
            _sync(fd)
        closing, fd = fd, -1
        os.close(closing)
        if replace:
            os.replace(temp, name, src_dir_fd=dfd, dst_dir_fd=dfd)
        else:
            try:
                os.link(
                    temp, name, src_dir_fd=dfd, dst_dir_fd=dfd, follow_symlinks=False
                )
            except FileExistsError:
                created = False
            folder.remove_file(temp, identity, published=name if created else None)
        identity = None
        if durable:
            _sync(dfd)
    except BaseException as exc:
        if fd >= 0:
            os.close(fd)
        if identity is not None:
            try:
                folder.remove_file(temp, identity)
            except FileNotFoundError:
                # The rename completed before a later step failed.
                identity = None
            except OSError as cleanup:
                raise os_error("file", cleanup, paths=[target]) from None
        if isinstance(exc, OSError):
            raise os_error("file", exc, paths=[target]) from None
        if isinstance(exc, NotImplementedError):
            raise HarnessError("file_unsupported", paths=[target]) from None
        raise
    finally:
        os.close(dfd)
    return created


def sweep_stale_temps(
    directory: str | os.PathLike[str],
    *,
    min_age_s: float | None = 3600.0,
    clock: Clock = SYSTEM,
    of: re.Pattern[str] | None = None,
) -> int:
    """Remove temp files that `atomic_write` left behind when a writer was killed, and return how many.

    With ``of`` only those for a file whose whole name it matches. Who holds the one lock of these files can take them at
    any age, with ``min_age_s=None``. Then no clock is asked, which can have been set back.

    Only names of the exact temp form (``.<name>.<16 hex>.tmp`` or ``.<name>.locked.tmp``), regular, ours, and last
    changed at least ``min_age_s`` ago. A live write takes milliseconds, so an hour old is never a live one."""
    cutoff = clock.now_ns() / 1_000_000_000 - (min_age_s or 0)
    removed = 0

    folder = Path(directory)
    try:
        with _directories.directory(folder) as fd:
            area = fs.SafeDir(folder, fd)
            for name in os.listdir(fd):
                if not _TEMP_RE.fullmatch(name):
                    continue
                if of and not of.fullmatch(name[1:].rsplit(".", 2)[0]):
                    continue
                try:
                    info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                    if (
                        stat.S_ISREG(info.st_mode)
                        and info.st_uid == os.geteuid()
                        and info.st_nlink == 1
                        and (min_age_s is None or info.st_mtime <= cutoff)
                    ):
                        area.remove_file(name, info)
                        removed += 1
                except FileNotFoundError:
                    continue
    except OSError as exc:
        raise os_error("file", exc, paths=[directory]) from None
    return removed


def _lock_failed(lock_path: str | os.PathLike[str], exc: OSError) -> HarnessError:
    return HarnessError(
        "state_lock_failed",
        paths=[lock_path],
        detail={"errno": errno.errorcode.get(exc.errno or 0, "E0")},
    )


# https://codebrowser.dev/linux/linux/include/uapi/linux/magic.h.html
# LL_SUPER_MAGIC comes from the Lustre header instead:
# https://raw.githubusercontent.com/lustre/lustre-release/master/include/uapi/linux/lustre/lustre_user.h
_UNSUPPORTED_LINUX_FS: Final = {
    0x6969: "nfs",
    0x65735546: "fuse",
    0xFF534D42: "cifs",
    0xFE534D42: "smb2",
    0x517B: "smb",
    0x01021997: "9p",
    0x00C36400: "ceph",
    0x0BD00BD0: "lustre",
    0x5346414F: "afs",  # AFS_SUPER_MAGIC
    0x6B414653: "afs",  # AFS_FS_MAGIC
}

_FSTATFS_SYMBOL: Final = (
    "fstatfs$INODE64"
    if sys.platform == "darwin" and os.uname().machine == "x86_64"
    else "fstatfs"
)


def _lock_libc() -> ctypes.CDLL:
    # CDLL caches attributes. Configure the shared function before any threads use it.
    library = ctypes.CDLL(None, use_errno=True)
    probe = getattr(library, _FSTATFS_SYMBOL, None)
    if probe is not None:
        probe.argtypes = [ctypes.c_int, ctypes.c_void_p]
        probe.restype = ctypes.c_int
    return library


_LIBC = _lock_libc()


# fstatvfs omits the filesystem type. Query the actual open descriptor so path
# changes and bind mounts cannot make the probe describe a different filesystem.
def _lock_filesystem(fd: int) -> str:
    """Identify mounts where the local open-description flock contract cannot be assumed."""
    # Linux statfs starts with a native word (f_type). Darwin's 64-bit statfs
    # has a 16-byte f_fstypename at byte 72, followed by two MAXPATHLEN paths
    # and 32 bytes of flags/reserved space (sys/mount.h).
    darwin = sys.platform == "darwin"
    if not darwin and sys.platform != "linux":
        raise OSError(errno.ENOTSUP, "filesystem probe unavailable")
    probe = getattr(_LIBC, _FSTATFS_SYMBOL, None)
    if probe is None:
        raise OSError(errno.ENOSYS, "filesystem probe unavailable")
    buffer = ctypes.create_string_buffer(72 + 16 + 2 * 1024 + 32)
    if probe(fd, buffer) != 0:
        raise OSError(ctypes.get_errno(), "filesystem probe failed")
    if darwin:
        name = buffer.raw[72:88].split(b"\0", 1)[0].lower()
        if not name:
            raise OSError(errno.EIO, "filesystem type unavailable")
        if name.startswith(b"nfs"):
            return "nfs"
        if name in (b"smbfs", b"afpfs", b"webdav"):
            return name.decode("ascii")
        return "fuse" if b"fuse" in name else "local"
    magic = ctypes.c_ulong.from_buffer(buffer).value
    return _UNSUPPORTED_LINUX_FS.get(magic, "local")


def _open_lock_file(path: str | os.PathLike[str]) -> tuple[int, os.stat_result]:
    """Open (creating 0600) a lock or turnstile file: a regular file, ours, one link, never a symlink."""
    flags = os.O_RDWR | os.O_CREAT | _CLOEXEC | _NOFOLLOW | _NONBLOCK
    try:
        fd = os.open(path, flags, FILE_MODE)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise _unsafe(path, "symlink") from None
        raise _lock_failed(path, exc) from None
    try:
        filesystem = _lock_filesystem(fd)
        if filesystem != "local":
            raise HarnessError(
                "state_lock_unsupported",
                paths=[path],
                detail={"filesystem": filesystem},
            )
        info = _check_regular(fd, path)
    except HarnessError:
        os.close(fd)
        raise
    except OSError as exc:
        os.close(fd)
        raise _lock_failed(path, exc) from None
    return fd, info


def _flock(
    fd: int,
    lock_path: str | os.PathLike[str],
    start: float,
    deadline: float | None,
    *,
    mode: int = fcntl.LOCK_EX,
) -> None:
    """Block in the kernel for an unlimited wait. Only timed waits poll against the common deadline."""
    if deadline is None:
        try:
            fcntl.flock(fd, mode)  # an interrupted wait is retried by Python itself
        except OSError as exc:
            raise _lock_failed(lock_path, exc) from None
        return
    delay = 0.001
    while True:
        try:
            fcntl.flock(fd, mode | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            now = time.monotonic()
            if now >= deadline:
                waited = round((now - start) * 1000)
                raise HarnessError(
                    "state_lock_busy", paths=[lock_path], detail={"waited_ms": waited}
                ) from None
            pause = delay * (0.5 + random.random())
            time.sleep(min(pause, deadline - now))
            delay = min(delay * 2, _LOCK_MAX_DELAY_S)
        except InterruptedError:
            continue
        except OSError as exc:
            raise _lock_failed(lock_path, exc) from None


# The locks held in this process, by (device, inode) of the lock file and the holding thread. Only a nested
# acquisition by the holding thread could wait on itself, so only that is refused; another thread has its own
# descriptor, conflicts like another process, and waits its turn.
_held: set[tuple[int, int, int]] = set()
_held_guard = threading.Lock()


def _forget_held_in_child() -> None:
    """A forked child is a new holder context: it starts with no held locks and a fresh guard (the parent's guard
    may have been taken by a thread that does not exist in the child)."""
    global _held, _held_guard
    _held = set()
    _held_guard = threading.Lock()


os.register_at_fork(after_in_child=_forget_held_in_child)


@contextlib.contextmanager
def exclusive_lock(
    lock_path: str | os.PathLike[str], *, timeout_s: float | None = 5.0
) -> Generator[None]:
    """Hold an exclusive ``flock`` on ``lock_path`` (created 0600, never removed) for the ``with`` block.

    **Fair hand-off.** A waiter first takes the turnstile ``<lock_path>.turn``, then the lock, then drops the
    turnstile, always in that order. A process that has just released the lock must pass the turnstile again, which
    the next waiter holds, so it cannot take the lock straight back. Timed waits poll with jitter.
    Known remote, cluster and FUSE filesystems are refused on either descriptor with ``state_lock_unsupported``.

    ``timeout_s`` is one budget for the turnstile and the lock together; past it, ``state_lock_busy`` with the total
    ``waited_ms``. ``timeout_s=0`` tries once. ``timeout_s=None`` waits without a limit (both waits block
    in the kernel): use it only where something else bounds the run, never in a hook.

    A nested acquisition of the same lock file by the thread that holds it is refused at once with
    ``state_lock_reentrant``: it could only wait on itself. Another thread of the same process waits its turn like
    another process. Both files are flocks, so a holder that dies releases them.

    **Fork.** A child forked without exec starts with no held locks. If it was forked inside the ``with`` block it
    shares the parent's open lock description, so the lock stays held until both have closed it or one unlocks it;
    the child's own `exclusive_lock` on that file waits (or is busy), it is not refused as re-entry."""
    with _lock(lock_path, timeout_s, fcntl.LOCK_EX):
        yield


@contextlib.contextmanager
def shared_lock(
    lock_path: str | os.PathLike[str], *, timeout_s: float | None = 5.0
) -> Generator[None]:
    """Admit concurrent readers with the same budget and no re-entry as exclusive_lock.

    Each reader takes the turnstile exclusively, so a writer there can drain existing readers.
    """
    with _lock(lock_path, timeout_s, fcntl.LOCK_SH):
        yield


@contextlib.contextmanager
def _lock(
    lock_path: str | os.PathLike[str], timeout_s: float | None, mode: int
) -> Generator[None]:
    fd, info = _open_lock_file(lock_path)
    try:
        key = (info.st_dev, info.st_ino, threading.get_ident())
        with _held_guard:
            if key in _held:
                raise HarnessError("state_lock_reentrant", paths=[lock_path])
        start = time.monotonic()
        deadline = start + max(0.0, timeout_s) if timeout_s is not None else None
        turn, _ = _open_lock_file(f"{os.fspath(lock_path)}.turn")
        try:
            _flock(turn, lock_path, start, deadline)
            _flock(fd, lock_path, start, deadline, mode=mode)
        finally:
            os.close(turn)  # releases the turnstile, whether the lock was taken or not
        with _held_guard:
            _held.add(key)
        try:
            yield
        finally:
            with _held_guard:
                _held.discard(key)
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def lock_is_held(lock_path: str | os.PathLike[str], *, or_shared: bool = False) -> bool:
    """Whether somebody holds the exclusive lock at this moment, in this process or another, and with ``or_shared``
    whether anybody holds the lock in either way. For a reader: it needs no right to write, creates nothing, and a
    missing file means that nobody holds it. It takes a shared lock for an instant (an exclusive one with
    ``or_shared``), so whoever takes the lock should wait a moment instead of trying once."""
    try:
        fd = os.open(lock_path, os.O_RDONLY | _CLOEXEC | _NOFOLLOW | _NONBLOCK)
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise os_error("state_lock", exc, paths=[lock_path]) from None
    try:
        mode = fcntl.LOCK_EX if or_shared else fcntl.LOCK_SH
        fcntl.flock(fd, mode | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError as exc:
        raise os_error("state_lock", exc, paths=[lock_path]) from None
    finally:
        os.close(fd)  # releases it too
    return False


def _state_path(path: str | os.PathLike[str]) -> Path:
    absolute = Path(path).absolute()
    if ".." in absolute.parts or "\0" in str(absolute):
        raise HarnessError("file_path_invalid", paths=[path])
    return absolute


@contextlib.contextmanager
def open_dir_below(
    path: str | os.PathLike[str], *, base: str | os.PathLike[str]
) -> Generator[int | None]:
    """Open the directory ``path`` for reading, reached from ``base`` one name at a time.

    ``base`` is the caller's anchor: resolve it first. From it down to ``path`` no name may be a symlink, each
    must be a directory and belong to this user, otherwise ``file_unsafe`` says which of the three
    (``symlink``, ``not_dir``, ``owner``). A link is refused, never followed. Yields ``None`` if ``base`` or a
    directory below it is not there. Creates nothing and changes no mode."""
    target = _state_path(path)
    top = _state_path(base)
    if not target.is_relative_to(top):
        raise HarnessError(
            "file_path_invalid", paths=[target], detail={"reason": "outside_base"}
        )
    names = target.relative_to(top).parts
    with contextlib.ExitStack() as stack:
        try:
            leaf = _directories.open_path(
                stack, names, base=top, owner="user", missing="none"
            )
        except _directories.Refused as refusal:
            shown = top.joinpath(*names[: refusal.depth])
            if refusal.why == "error" and refusal.error is not None:
                raise os_error("state", refusal.error, paths=[shown]) from None
            if refusal.why == "name":
                raise HarnessError("file_path_invalid", paths=[shown]) from None
            reasons = {"link": "symlink", "not_folder": "not_dir", "owner": "owner"}
            raise _unsafe(shown, reasons[refusal.why]) from None
        yield leaf


def read_bytes(
    path: str | os.PathLike[str], *, dir_fd: int | None = None, shown: str | None = None
) -> bytes | None:
    """What one of the harness's own files holds, or None if there is none. Anything else is loud.

    With ``dir_fd``, ``path`` is a name in that directory and ``shown`` is its whole path for a message."""
    name, path = path, shown or path
    try:
        fd = os.open(
            name, os.O_RDONLY | _CLOEXEC | _NOFOLLOW | _NONBLOCK, dir_fd=dir_fd
        )
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise _unsafe(path, "symlink") from None
        raise os_error("state", exc, paths=[path]) from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise _unsafe(path, "not_regular")
        if info.st_uid != os.geteuid():
            raise _unsafe(path, "owner")
        chunks: list[bytes] = []
        while chunk := os.read(fd, 1 << 20):
            chunks.append(chunk)
    except OSError as exc:
        raise os_error("state", exc, paths=[path]) from None
    finally:
        os.close(fd)
    return b"".join(chunks)


def _read_json(
    path: str, default: JSON, *, dir_fd: int | None = None, shown: str | None = None
) -> JSON:
    """A missing file gives a copy of ``default``; anything unreadable is loud."""
    data = read_bytes(path, dir_fd=dir_fd, shown=shown)
    if data is None:
        return copy.deepcopy(default)
    path = shown or path
    try:
        value: JSON = json.loads(data.decode("utf-8"))
    except UnicodeDecodeError:
        raise HarnessError(
            "state_file_invalid", paths=[path], detail={"reason": "utf8"}
        ) from None
    except json.JSONDecodeError as exc:
        raise HarnessError(
            "state_file_invalid",
            paths=[path],
            detail={"reason": "json", "line": exc.lineno, "col": exc.colno},
        ) from None
    return value


def read_state(
    path: str | os.PathLike[str],
    *,
    default: JSON = None,
    base: str | os.PathLike[str] | None = None,
) -> JSON:
    """Read a state file written by `update_state`, without the lock. Safe, because writes only rename complete
    files into place. Missing gives a copy of ``default`` (``{}`` when ``None``); a corrupt file is
    ``state_file_invalid``, never the default.

    Without ``base`` only the file's own name is protected from being a symlink. With ``base`` the file is
    reached through `open_dir_below`, so nothing from ``base`` down is a link or someone else's."""
    fallback: JSON = {} if default is None else default
    if base is None:
        return _read_json(os.path.abspath(path), fallback)
    target = _state_path(path)
    with open_dir_below(target.parent, base=base) as folder:
        if folder is None:
            return copy.deepcopy(fallback)
        return _read_json(target.name, fallback, dir_fd=folder, shown=str(target))


def may_write(path: Path) -> bool:
    """Whether this session may write a file and create others beside it. The file and its folders need not exist."""
    folder = path.parent
    while not folder.exists():
        folder = folder.parent
    return os.access(folder, os.W_OK) and (
        not path.exists() or os.access(path, os.W_OK)
    )


def stored_text(raw: bytes) -> str:
    """Text as a store of ours has it. The name of a file that is not UTF-8 comes with half characters. SQLite takes those
    out of JSON as they are, but Python would refuse the whole answer. What is really damaged stays an error of the store."""
    import sqlite3

    try:
        return raw.decode("utf-8", "surrogatepass")
    except UnicodeDecodeError:
        raise sqlite3.OperationalError("a text in the store is damaged") from None


def open_sqlite(
    path: Path,
    *,
    write: bool = False,
    timeout: float = 5,
    isolation_level: Literal["DEFERRED"] | None = "DEFERRED",
) -> sqlite3.Connection:
    """Open one of the harness's own stores.

    SQLite wants to create its shared files beside a store, also for reading, once its last writer has closed it. A
    session that may not write there reads a store whose changes are all in the main file from a copy in memory.
    SQLite could read the file as unchangeable instead, and then a writer that comes meanwhile gives an answer
    that is half old and half new, and nobody notices.

    Only for our own stores: whoever writes one of them keeps its log beside it until everything is in the main file."""

    # Most hooks need no store, and they start more often than anything else.
    import sqlite3

    def connect(name: str) -> sqlite3.Connection:
        db = sqlite3.connect(
            name, uri=True, timeout=timeout, isolation_level=isolation_level
        )
        db.text_factory = stored_text
        return db

    if write:
        return connect(path.as_uri() + "?mode=rwc")
    whole = None if may_write(path) else _settled_store(path)
    if whole is None:
        return connect(path.as_uri() + "?mode=ro")
    db = connect(":memory:")
    if whole:
        db.deserialize(whole)
    db.execute("PRAGMA query_only=ON")
    return db


_readers = threading.local()


@contextlib.contextmanager
def reuse_readers() -> Generator[None]:
    """Keep idle listener connections. No transaction may span questions."""
    held: dict[tuple[str, float], tuple[os.stat_result, sqlite3.Connection]] = {}
    _readers.held = held
    try:
        yield
    finally:
        del _readers.held
        for _, db in held.values():
            db.close()


@contextlib.contextmanager
def connection(
    at: Path,
    wait: float,
    connect: Callable[[], sqlite3.Connection] | None = None,
    *,
    write: bool = False,
) -> Generator[sqlite3.Connection]:
    """One idle connection per store name and wait policy. Recheck the physical file, including after replacement.
    Nested readers have their own connection. A read-only copy in memory must never be reused."""
    held: dict[tuple[str, float], tuple[os.stat_result, sqlite3.Connection]] | None = (
        getattr(_readers, "held", None)
    )
    make = connect or (
        lambda: open_sqlite(
            at, timeout=wait, write=write, isolation_level=None if write else "DEFERRED"
        )
    )
    if held is None or (
        not connect
        and (at.parent.name == "migrations" or not may_write(at) or not at.exists())
    ):
        with contextlib.closing(make()) as db:
            yield db
        return
    key = ("T3" if connect else f"{write}:{at}", wait)
    info = at.stat()
    old = held.pop(key, None)
    if old and not os.path.samestat(old[0], info):
        old[1].close()
        old = None
    db = old[1] if old else make()
    try:
        yield db
        db.rollback()
        db.row_factory = None
        if key not in held:
            held[key] = info, db
    finally:
        if key not in held or held[key][1] is not db:
            db.close()


def share_sqlite(db: sqlite3.Connection) -> str:
    """Let others read this store while one writes (WAL), and say which mode it has now.

    The first writer of a new store has to be alone for this one step. SQLite refuses it at once if it is not: the step
    already reads when it wants to write, and there SQLite's own waiting never applies. So several sessions that open
    a new store in the same moment wait here, together no longer than this connection waits for anything else."""
    import sqlite3

    begun, pause, allowed = time.monotonic(), 0.001, None
    try:
        while True:
            try:
                # harness: allow-loop-io one step of one connection, until it goes through
                return str(db.execute("PRAGMA journal_mode=WAL").fetchone()[0])
            except sqlite3.OperationalError as error:
                if getattr(error, "sqlite_errorcode", 0) & 0xFF != sqlite3.SQLITE_BUSY:
                    raise
                if allowed is None:
                    # harness: allow-loop-io one step of one connection, until it goes through
                    allowed = int(db.execute("PRAGMA busy_timeout").fetchone()[0])
                left = begun + allowed / 1000 - time.monotonic()
                if left <= 0:
                    raise
            time.sleep(min(pause, left))
            pause = min(2 * pause, 0.05)
            # The next try can also wait inside SQLite, for whoever writes just then.
            left = max(0.0, begun + allowed / 1000 - time.monotonic())
            # harness: allow-loop-io one step of one connection, until it goes through
            db.execute(f"PRAGMA busy_timeout={int(left * 1000)}")
    finally:
        if allowed is not None:
            db.execute(f"PRAGMA busy_timeout={allowed}")


def _settled_store(path: Path) -> bytes | None:
    """The whole store as it stood at one moment. None if its changes are still in the log, which SQLite reads.

    The file system gives times in ticks of one to ten milliseconds, so two changes in one tick look the same. A store
    that was changed just now is therefore looked at a little later. Then every further change has another time,
    unless the clock is set back in that very moment."""

    def look() -> tuple[int, int, int, int | None]:
        info = path.stat()
        try:
            log = path.with_name(path.name + "-wal").stat().st_size
        except FileNotFoundError:
            log = None
        return info.st_ino, info.st_size, info.st_mtime_ns, log

    try:
        for _ in range(2):
            if abs(time.time_ns() - path.stat().st_mtime_ns) < 2 * _TICK_NS:
                time.sleep(3 * _TICK_NS / 1e9)
            before = look()
            if before[-1]:
                return None
            whole = path.read_bytes()
            if look() == before and len(whole) == before[1]:
                # Bytes 18 and 19 say that there is a log. In memory there can be none, and it is empty.
                return (
                    whole[:18] + b"\1\1" + whole[20:]
                    if whole[18:20] == b"\2\2"
                    else whole
                )
    except OSError:
        raise _sqlite_error("unable to open database file", "SQLITE_CANTOPEN") from None
    raise _sqlite_error("the store changed twice while it was read", "SQLITE_BUSY")


def _sqlite_error(text: str, name: str) -> sqlite3.OperationalError:
    """As SQLite itself raises it, so that every caller does with it what it does with that."""
    import sqlite3

    error = sqlite3.OperationalError(text)
    error.sqlite_errorname = name
    error.sqlite_errorcode = getattr(sqlite3, name)
    return error


def _state_bytes(value: JSON, target: str) -> bytes:
    """Canonical representation keeps JSON types distinct even when Python equality does not."""
    try:
        text = json.dumps(
            value, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False
        )
        return (text + "\n").encode("utf-8")
    except TypeError, ValueError:
        raise HarnessError("state_value_invalid", paths=[target]) from None


def update_state(
    path: str | os.PathLike[str],
    fn: Callable[[JSON], JSON],
    *,
    default: JSON = None,
    mode: int = FILE_MODE,
    timeout_s: float | None = 5.0,
) -> JSON:
    """Read-modify-write a JSON state file under an exclusive lock, and return the new value.

    The lock is ``.<name>.lock`` beside the file. ``fn`` gets a copy of the current value (a copy of ``default``, or
    ``{}``, when the file is missing). If its canonical JSON is unchanged nothing is written; otherwise the value is written
    as sorted, indented UTF-8 JSON through `atomic_write`, under the lock, with the fixed temp name
    ``.<name>.locked.tmp`` (a stale one from a dead holder is replaced). An exception in ``fn`` writes nothing. A
    corrupt file raises ``state_file_invalid`` and is never reset. A value JSON cannot hold raises
    ``state_value_invalid``. ``timeout_s`` is `exclusive_lock`'s (``None``: no limit)."""
    target = os.path.abspath(path)
    parent, name = os.path.split(target)
    start: JSON = {} if default is None else default
    with exclusive_lock(os.path.join(parent, f".{name}.lock"), timeout_s=timeout_s):
        old = _read_json(target, start)
        new = fn(copy.deepcopy(old))
        data = _state_bytes(new, target)
        if data == _state_bytes(old, target):
            return new
        atomic_write(target, data, mode=mode, _temp_name=f".{name}.locked.tmp")
        return new
