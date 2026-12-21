"""Bind mapped tests to the live files outside their target tree."""

import hashlib
import os
import stat
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from harness_core import parity
from harness_core.errors import HarnessError
from harness_core.leak.repository import git

PLAIN_NOTE = "Without Git, only targets, selected tests and loader filenames are bound."
UNREADABLE = "Receipt not reusable: could not read all local changes or loader files."
MOVED = "Receipt not reusable: repository inputs changed while the tests ran."
DOMAIN = "mapped-v2"


@dataclass(frozen=True)
class Snapshot:
    digest: str
    scope: str
    head: bytes = b""
    files: dict[str, bytes] = field(
        default_factory=dict[str, bytes], compare=False, repr=False
    )

    def bind(self, runner: str) -> str:
        if not runner:
            return ""
        key = hashlib.sha256((runner + self.digest).encode()).hexdigest()
        return f"{DOMAIN}:{self.scope}:{key}"

    def changes(self, other: Snapshot) -> set[str]:
        return {
            name
            for name in self.files.keys() | other.files.keys()
            if self.files.get(name) != other.files.get(name)
        }


def _records(data: bytes) -> list[bytes]:
    if not data:
        return []
    if not data.endswith(b"\0"):
        raise ValueError("incomplete Git output")
    return data[:-1].split(b"\0")


def _status(repo: Path, targets: set[str]) -> tuple[bytes, dict[str, bytes]]:
    # Expanding renames binds both the removed and the added path. Porcelain v2
    # includes index identity even for a staged edit hidden by another local edit.
    rows = parity.read(
        repo,
        "status",
        "--porcelain=v2",
        "--branch",
        "--no-ahead-behind",
        "-z",
        "-uall",
        "--no-renames",
        "--ignore-submodules=none",
    )
    head = b""
    changes: dict[str, bytes] = {}
    for row in _records(rows):
        if row.startswith(b"# "):
            if row.startswith(b"# branch.oid "):
                head = row.removeprefix(b"# branch.oid ")
            continue
        if row.startswith(b"1 "):
            *meta, raw = row.split(b" ", 8)
            if len(meta) != 8 or meta[2] != b"N...":
                raise ValueError("incomplete or nested repository")
            info = b" ".join(meta)
        elif row.startswith(b"? "):
            raw, info = row[2:], b"?"
        else:
            raise ValueError("unmerged or unknown Git status")
        name = os.fsdecode(raw)
        if not name or Path(name).is_absolute() or ".." in Path(name).parts:
            raise ValueError("invalid Git path")
        if name not in targets:
            # A staged deletion and an untracked replacement can share a path.
            changes[name] = changes.get(name, b"") + info + b"\0"
    if not head:
        raise ValueError("missing Git status header")
    return head, changes


def _contents(path: Path) -> bytes:
    if path.parent.resolve() != path.parent:
        raise ValueError("linked parent")
    try:
        info = path.lstat()
    except FileNotFoundError:
        return b"absent"
    mode = str(info.st_mode).encode() + b":"
    if stat.S_ISLNK(info.st_mode):
        return mode + os.fsencode(os.readlink(path))
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("nonregular input")

    def opener(name: str, flags: int) -> int:
        return os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK)

    with open(path, "rb", opener=opener) as stream:
        if not os.path.samestat(info, os.fstat(stream.fileno())):
            raise ValueError("input replaced")
        content = hashlib.file_digest(stream, "sha256").digest()
    after = path.lstat()
    if not os.path.samestat(info, after) or info.st_ctime_ns != after.st_ctime_ns:
        raise ValueError("input changed")
    return mode + content


def capture(
    repo: Path,
    targets: Sequence[str],
    loaders: set[str],
) -> Snapshot:
    """One status and one ignored-name query, independent of the number of paths."""
    try:
        try:
            marker = (repo / ".git").lstat()
        except FileNotFoundError:
            marker = None
        if marker is not None:
            if not (stat.S_ISDIR(marker.st_mode) or stat.S_ISREG(marker.st_mode)):
                raise ValueError("unrecognized Git metadata")
            head, changes = _status(repo, set(targets))
            names = b"".join(os.fsencode(name) + b"\0" for name in sorted(loaders))
            ignored = git(
                repo,
                "--no-optional-locks",
                "check-ignore",
                "--stdin",
                "-z",
                data=names,
                missing=True,
            )
            for raw in _records(ignored):
                name = os.fsdecode(raw)
                if name not in loaders:
                    raise ValueError("unexpected loader path")
                changes.setdefault(name, b"ignored")
            scope = "tree"
        else:
            head = b""
            changes = dict.fromkeys(loaders, b"loader")
            scope = "plain"

        digest = hashlib.sha256()
        files: dict[str, bytes] = {}
        for name, metadata in sorted(changes.items()):
            content = _contents(repo / name)
            if scope == "tree" and (metadata != b"ignored" or content != b"absent"):
                scope = "local"
            item = hashlib.sha256()
            for value in (os.fsencode(name), metadata, content):
                item.update(len(value).to_bytes(8, "big"))
                item.update(value)
            files[name] = item.digest()
            digest.update(files[name])
        return Snapshot(digest.hexdigest(), scope, head, files)
    except HarnessError, OSError, ValueError:
        return Snapshot("", "unknown")
