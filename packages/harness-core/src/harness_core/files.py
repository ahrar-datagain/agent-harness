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
_TICK_NS: Final = 10_000_000


def _unsafe(path: str | os.PathLike[str], reason: str) -> HarnessError:
    return HarnessError("file_unsafe", paths=[path], detail={"reason": reason})


def _open_dir_nofollow(path: str) -> int:
    return os.open(path, os.O_RDONLY | _DIRECTORY | _NOFOLLOW | _CLOEXEC | _NONBLOCK)


def _hold_dir(path: str, *, create: bool) -> None:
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
            os.fchmod(fd, DIR_MODE)
        finally:
            os.close(fd)
    except OSError as exc:
        raise os_error("file", exc, paths=[path]) from None


def ensure_private_dir(
    path: str | os.PathLike[str], *, base: str | os.PathLike[str] | None = None
) -> Path:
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
    0x5346414F: "afs",
    0x6B414653: "afs",
}

_FSTATFS_SYMBOL: Final = (
    "fstatfs$INODE64"
    if sys.platform == "darwin" and os.uname().machine == "x86_64"
    else "fstatfs"
)


def _lock_libc() -> ctypes.CDLL:
    library = ctypes.CDLL(None, use_errno=True)
    probe = getattr(library, _FSTATFS_SYMBOL, None)
    if probe is not None:
        probe.argtypes = [ctypes.c_int, ctypes.c_void_p]
        probe.restype = ctypes.c_int
    return library


_LIBC = _lock_libc()


def _lock_filesystem(fd: int) -> str:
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
    if deadline is None:
        try:
            fcntl.flock(fd, mode)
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


_held: set[tuple[int, int, int]] = set()
_held_guard = threading.Lock()


def _forget_held_in_child() -> None:
    global _held, _held_guard
    _held = set()
    _held_guard = threading.Lock()


os.register_at_fork(after_in_child=_forget_held_in_child)


@contextlib.contextmanager
def exclusive_lock(
    lock_path: str | os.PathLike[str], *, timeout_s: float | None = 5.0
) -> Generator[None]:
    with _lock(lock_path, timeout_s, fcntl.LOCK_EX):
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
            os.close(turn)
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
        os.close(fd)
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
    fallback: JSON = {} if default is None else default
    if base is None:
        return _read_json(os.path.abspath(path), fallback)
    target = _state_path(path)
    with open_dir_below(target.parent, base=base) as folder:
        if folder is None:
            return copy.deepcopy(fallback)
        return _read_json(target.name, fallback, dir_fd=folder, shown=str(target))


def may_write(path: Path) -> bool:
    folder = path.parent
    while not folder.exists():
        folder = folder.parent
    return os.access(folder, os.W_OK) and (
        not path.exists() or os.access(path, os.W_OK)
    )


def stored_text(raw: bytes) -> str:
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


def has_schema(db: sqlite3.Connection) -> bool:
    return db.execute("SELECT 1 FROM sqlite_schema").fetchone() is not None


def share_sqlite(db: sqlite3.Connection) -> str:
    import sqlite3

    begun, pause, allowed = time.monotonic(), 0.001, None
    try:
        while True:
            try:
                return str(db.execute("PRAGMA journal_mode=WAL").fetchone()[0])
            except sqlite3.OperationalError as error:
                if getattr(error, "sqlite_errorcode", 0) & 0xFF != sqlite3.SQLITE_BUSY:
                    raise
                if allowed is None:
                    allowed = int(db.execute("PRAGMA busy_timeout").fetchone()[0])
                left = begun + allowed / 1000 - time.monotonic()
                if left <= 0:
                    raise
            time.sleep(min(pause, left))
            pause = min(2 * pause, 0.05)
            left = max(0.0, begun + allowed / 1000 - time.monotonic())
            db.execute(f"PRAGMA busy_timeout={int(left * 1000)}")
    finally:
        if allowed is not None:
            db.execute(f"PRAGMA busy_timeout={allowed}")


def _settled_store(path: Path) -> bytes | None:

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
                # Both say 2 if there is a log, and in memory there can be none: https://www.sqlite.org/fileformat2.html#file_format_version_numbers
                return (
                    whole[:18] + b"\1\1" + whole[20:]
                    if whole[18:20] == b"\2\2"
                    else whole
                )
    except OSError:
        raise _sqlite_error("unable to open database file", "SQLITE_CANTOPEN") from None
    raise _sqlite_error("the store changed twice while it was read", "SQLITE_BUSY")


def _sqlite_error(text: str, name: str) -> sqlite3.OperationalError:
    import sqlite3

    error = sqlite3.OperationalError(text)
    error.sqlite_errorname = name
    error.sqlite_errorcode = getattr(sqlite3, name)
    return error


def busy(exc: BaseException) -> bool:
    import sqlite3

    code = getattr(exc, "sqlite_errorcode", 0) & 0xFF
    return code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)


def _state_bytes(value: JSON, target: str) -> bytes:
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
