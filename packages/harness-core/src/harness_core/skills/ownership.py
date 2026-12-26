"""Ownership evidence is kept outside discovery. Never inspect a foreign target."""

import ctypes
import errno
import hashlib
import json
import os
import stat
import sys
import tempfile
from collections.abc import Generator, Mapping
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import asdict, dataclass
from pathlib import Path
from threading import Lock
from typing import Any, cast

from harness_core import files, fs
from harness_core.errors import HarnessError
from harness_core.paths import safe_name

from . import tree
from .manifest import DIGEST

SCHEMA = "agent-harness/skill-ownership/1"


@dataclass(frozen=True)
class Identity:
    mode: str
    owner_uid: int
    dev: int
    ino: int
    target: str | None
    copy_id: str | None


# struct file_handle from fcntl.h, with MAX_HANDLE_SZ bytes for f_handle.
class Handle(ctypes.Structure):
    _fields_ = [
        ("size", ctypes.c_uint),
        ("kind", ctypes.c_int),
        ("body", ctypes.c_ubyte * 128),
    ]


def identity_unavailable() -> str:
    """Darwin copy mode awaits a proven identity. Links do not need this probe."""
    if sys.platform == "darwin":
        return "skill_darwin_copy_unsupported"
    return "skill_identity_unsupported"


def copy_generation(path: Path, dir_fd: int | None = None) -> str | None:
    """A directory inode may be recycled immediately after removal.

    Linux file_handle is an opaque filesystem identity, distinct across
    generations on the probed filesystem. Only its digest enters the receipt.
    """
    if sys.platform != "linux":
        return None
    name_to_handle = getattr(
        ctypes.CDLL(None, use_errno=True), "name_to_handle_at", None
    )
    if name_to_handle is None:
        return None

    name_to_handle.argtypes = [
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.POINTER(Handle),
        ctypes.POINTER(ctypes.c_int),
        ctypes.c_int,
    ]
    name_to_handle.restype = ctypes.c_int
    handle = Handle(128)
    mount = ctypes.c_int()
    with (
        tree.directory(path.parent) if dir_fd is None else nullcontext(dir_fd)
    ) as parent:
        ctypes.set_errno(0)
        if name_to_handle(
            parent, os.fsencode(path.name), ctypes.byref(handle), ctypes.byref(mount), 0
        ):
            code = ctypes.get_errno()
            if code in (errno.ENOSYS, errno.EOPNOTSUPP, errno.EOVERFLOW):
                return None
            raise OSError(code, "file identity")
    if not 0 < handle.size <= 128:
        return None
    # The kernel mount id can change across boots. Exclude it and any padding.
    kind = handle.kind.to_bytes(4, "big", signed=True)
    return hashlib.sha256(kind + bytes(handle.body[: handle.size])).hexdigest()


_PROVEN: dict[tuple[int, str], bool | None] = {}
_LOCK = Lock()


def _probe_generation(scratch: Path, mode: str) -> bool | None:
    def make(path: Path) -> None:
        if mode == "link":
            path.symlink_to("probe")
        else:
            path.mkdir()

    with tempfile.TemporaryDirectory(dir=scratch) as area:
        first, second = Path(area) / "first", Path(area) / "second"
        make(first)
        original = copy_generation(first)
        if original is None:
            return None
        seen = {first.lstat().st_ino: original}
        first.rename(second)
        if copy_generation(second) != original:
            return False
        if mode == "copy":
            (second / "probe").touch()
            if copy_generation(second) != original:
                return False
            with fs.SafeDir.open(second, root=scratch) as sample:
                sample.remove_file("probe", (second / "probe").lstat())
        # A fresh inode trivially has a different handle. Require actual reuse.
        # Alone, the first recreation gets the inode back. While sixteen others made folders on the same
        # volume, 9 of 3,000 probes needed more than eight attempts and none more than twenty.
        # Bound setup to 64 attempts, then withhold the capability.
        for _ in range(64):
            with fs.SafeDir.open(Path(area), root=scratch) as parent:
                gone = parent.remove_link if mode == "link" else parent.remove_empty
                gone(second.name, second.lstat())
            make(second)
            inode = second.lstat().st_ino
            fresh = copy_generation(second)
            if fresh is None:
                return None
            if inode in seen:
                return fresh != seen[inode]
            seen[inode] = fresh
        return False


def stable_identity(scratch: Path, mode: str = "copy") -> bool | None:
    """True after observed reuse, False if unproven, None if unavailable.

    A folder and a link are asked about apart: what a volume does for one says
    nothing about the other.
    """
    if sys.platform != "linux":
        return None
    volume = scratch.stat().st_dev
    with _LOCK:
        if (volume, mode) not in _PROVEN:
            try:
                _PROVEN[volume, mode] = _probe_generation(scratch, mode)
            except OSError:
                raise HarnessError("skill_identity_probe_failed") from None
        return _PROVEN[volume, mode]


def identify(path: Path, *, dir_fd: int | None = None) -> Identity | None:
    name = path if dir_fd is None else path.name
    try:
        info = os.lstat(name, dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    target = os.readlink(name, dir_fd=dir_fd) if stat.S_ISLNK(info.st_mode) else None
    mode = (
        "link"
        if target is not None
        else "copy"
        if stat.S_ISDIR(info.st_mode)
        else "other"
    )
    generation = copy_generation(path, dir_fd) if mode == "copy" else None
    return Identity(mode, info.st_uid, info.st_dev, info.st_ino, target, generation)


def key(path: Path) -> str:
    """The name of the folder of records for a place in an agent's folder."""
    return hashlib.sha256(os.fsencode(path)).hexdigest()


@dataclass(frozen=True)
class Pending:
    old: Identity | None
    stage: str
    cross: bool
    previous_pin: str | None
    previous_identity: Identity | None = None
    aborting: bool = False
    quarantine: str | None = None
    # "creating", "retiring": a checkout link before it has its place and after it left it.
    phase: str = ""

    def document(self) -> dict[str, files.JSON]:
        # Keep prepared receipts from the original schema readable. A missing
        # destination can still have a committed receipt from an earlier repair.
        data = asdict(self)
        if not self.phase:
            del data["phase"]
        if self.previous_identity is None:
            del data["previous_identity"]
        if not self.aborting:
            del data["aborting"]
        if self.quarantine is None:
            del data["quarantine"]
        return data


@dataclass(frozen=True)
class Receipt:
    destination_key: str
    skill: str
    identity: Identity
    release_id: str
    generation: int
    pending: Pending | None
    checkout: bool = False

    def document(self) -> dict[str, files.JSON]:
        return {
            "schema": SCHEMA,
            **({"checkout": True} if self.checkout else {}),
            "destination_key": self.destination_key,
            "skill": self.skill,
            **asdict(self.identity),
            "release_id": self.release_id,
            "generation": self.generation,
            "pending": self.pending.document() if self.pending else None,
        }


def _identity(data: dict[str, Any], *, proven: bool = True) -> Identity:
    """``proven``: a folder needs its proof. One that stood in a place that a link took can be without."""
    fields = Identity(
        *(data[k] for k in ("mode", "owner_uid", "dev", "ino", "target", "copy_id"))
    )
    if (
        fields.mode not in ("copy", "link")
        or any(
            type(n) is not int or n < 0
            for n in (fields.owner_uid, fields.dev, fields.ino)
        )
        or fields.owner_uid not in (os.geteuid(), 0)
        or (
            fields.mode == "link"
            and (
                not isinstance(fields.target, str)
                or not fields.target
                or "\0" in fields.target
            )
        )
        or (fields.mode == "link" and fields.copy_id is not None)
        or (
            fields.mode == "copy"
            and (
                fields.target is not None
                or (proven and fields.copy_id is None)
                or not (fields.copy_id is None or DIGEST.fullmatch(fields.copy_id))
            )
        )
    ):
        raise ValueError
    return fields


def _parse(value: object) -> Receipt:
    data = cast(dict[str, Any], value)
    try:
        pending = None
        if data["pending"] is not None:
            op = data["pending"]
            stage = safe_name(op["stage"], what="stage")
            if type(op["cross"]) is not bool:
                raise ValueError
            prior = op["previous_pin"]
            if prior is not None and not DIGEST.fullmatch(prior):
                raise ValueError
            aborting = op.get("aborting", False)
            if type(aborting) is not bool:
                raise ValueError
            previous = op.get("previous_identity")
            if previous is not None and prior is None:
                raise ValueError
            quarantine = op.get("quarantine")
            if quarantine is not None:
                quarantine = safe_name(quarantine, what="quarantine")
            phase = op.get("phase", "")
            if phase not in ("", "creating", "retiring"):
                raise ValueError
            pending = Pending(
                _identity(op["old"], proven=False) if op["old"] else None,
                stage,
                op["cross"],
                prior,
                _identity(previous) if previous is not None else None,
                aborting,
                quarantine,
                phase,
            )
        record = Receipt(
            data["destination_key"],
            safe_name(data["skill"], what="skill"),
            _identity(data),
            data["release_id"],
            data["generation"],
            pending,
            data.get("checkout", False),
        )
        if (
            type(record.checkout) is not bool
            or (record.checkout and record.identity.mode != "link")
            or (pending and pending.phase and not record.checkout)
            or type(record.generation) is not int
            or record.generation < 1
            or not DIGEST.fullmatch(record.destination_key)
            or not DIGEST.fullmatch(record.release_id)
            or record.document() != data
        ):
            raise ValueError
        return record
    except ValueError, KeyError, TypeError, HarnessError:
        raise HarnessError("skill_ownership_invalid") from None


def external(path: Path | None) -> dict[str, Receipt]:
    if path is None:
        return {}
    try:
        with tree.directory(path.absolute().parent, owned=True) as parent:
            info = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
            if info.st_uid not in (0, os.geteuid()) or info.st_mode & 0o022:
                raise ValueError
            data = json.loads(tree.read(path, info))
        if not isinstance(data, list):
            raise ValueError
        result: dict[str, Receipt] = {}
        for item in cast(list[object], data):
            record = _parse(item)
            if record.pending or record.destination_key in result:
                raise ValueError
            result[record.destination_key] = record
        return result
    except OSError, ValueError, RecursionError:
        raise HarnessError("skill_ownership_invalid") from None


@contextmanager
def receipt_folder(private: Path) -> Generator[int | None]:
    """Apply the same checks before reading a receipt or narrowing its folder."""
    with ExitStack() as stack:
        try:
            fd = stack.enter_context(tree.directory(private, owned=True))
            folder = os.fstat(fd)
        except FileNotFoundError:
            yield None
            return
        except OSError, HarnessError:
            raise HarnessError("skill_receipt_folder_invalid") from None
        mode = stat.S_IMODE(folder.st_mode)
        if (
            folder.st_uid != os.geteuid()
            or mode & 0o022
            or mode & files.DIR_MODE != files.DIR_MODE
        ):
            raise HarnessError("skill_receipt_folder_invalid")
        yield fd


def _stored(private: Path) -> Receipt | None:
    """The inventory and the locked row must use the same receipt checks."""
    with receipt_folder(private) as fd:
        if fd is None:
            return None
        try:
            info = os.stat("receipt.json", dir_fd=fd, follow_symlinks=False)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != files.FILE_MODE
                or info.st_nlink != 1
            ):
                raise ValueError
            doc = files.read_state(private / "receipt.json", default=False)
            return _parse(doc) if doc is not False else None
        except FileNotFoundError:
            return None
        except OSError, HarnessError, ValueError, RecursionError:
            raise HarnessError("skill_receipt_invalid") from None


@dataclass(frozen=True)
class Destination:
    path: Path
    state: Path
    source: Path
    releases_root: Path | None
    mode: str
    checkout: bool = False

    @property
    def key(self) -> str:
        return key(self.path)

    @property
    def private(self) -> Path:
        return self.state / self.key

    @property
    def receipt(self) -> Path:
        return self.private / "receipt.json"

    def read(self, evidence: dict[str, Receipt]) -> Receipt | None:
        record = _stored(self.private) or evidence.get(self.key)
        if record and (
            record.destination_key != self.key or record.skill != self.path.name
        ):
            raise HarnessError("skill_receipt_invalid")
        return record

    def save(self, record: Receipt | None) -> None:
        files.update_state(
            self.receipt, lambda _: record.document() if record else False
        )

    def forget(self) -> None:
        # The destination lock is held. Never remove lock files or backups.
        with tree.directory(self.private, owned=True) as fd:
            # harness: allow-private-unlink Private skill ownership receipt under its destination lock.
            os.unlink(self.receipt.name, dir_fd=fd)
            os.fsync(fd)

    def approved_link(self, target: str) -> bool:
        """Only direct version children of an explicitly approved root can be cold."""
        root = self.releases_root
        if root is None:
            return False
        path = Path(target)
        if (
            path.name != self.path.name
            or path.parent.name != "skills"
            or path.parent.parent.parent != root
        ):
            return False
        try:
            version = safe_name(path.parent.parent.name, what="version")
            if target != str(root / version / "skills" / self.path.name):
                return False
            with tree.directory(root, owned=True):
                try:
                    with tree.directory(path, owned=True):
                        return True
                except FileNotFoundError:
                    return True  # Exact target whose release has disappeared.
        except OSError, HarnessError:
            return False

    def managed(self, identity: Identity, record: Receipt | None) -> bool:
        if identity.owner_uid not in (0, os.geteuid()):
            return False
        if record and record.identity == identity:
            return True
        return identity.target is not None and self.approved_link(identity.target)


def records(state: Path, *, unread: set[str] | None = None) -> dict[str, Receipt]:
    """Read every receipt in one pass over the state folder, by destination key.

    A receipt that fails the usual checks has no trustworthy name and is left
    out. ``unread`` collects the keys of those, so a caller that needs the
    reason reads only them again. A folder that holds no receipt is in neither.
    """
    result: dict[str, Receipt] = {}
    try:
        with tree.directory(state, owned=True) as parent:
            keys = os.listdir(parent)
    except FileNotFoundError:
        return result
    for key in keys:
        if not DIGEST.fullmatch(key):
            continue
        certain = False
        try:
            record = _stored(state / key)
        except HarnessError:
            record = None
        else:
            # A folder with only its lock holds no receipt, and that is certain.
            certain = record is None or record.destination_key == key
        if record and certain:
            result[key] = record
        elif not certain and unread is not None:
            unread.add(key)
    return result


def retired(
    state: Path, root: Path, homes: set[Path], active: Mapping[str, object]
) -> dict[Path, set[str]]:
    """Index only checkout receipts for the requested physical homes.

    Each candidate is read again under its destination lock before any change.
    Old receipts had no checkout tag, so only this checkout can retire those.
    """
    result: dict[Path, set[str]] = {}
    for key, record in records(state).items():
        name = record.skill
        if name in active or record.identity.mode != "link":
            continue
        source = root / "skills" / name
        if not record.checkout and record.identity.target != str(source):
            continue
        for home in homes:
            dest = Destination(home / name, state, source, None, "link", True)
            if dest.key == key == record.destination_key:
                result.setdefault(home, set()).add(name)
                break
    return result
