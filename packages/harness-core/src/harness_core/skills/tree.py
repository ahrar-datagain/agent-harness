"""Shared file walk for release generation, validation and installed skill comparisons."""

import hashlib
import os
import stat
import unicodedata
from collections.abc import Generator, Iterable
from contextlib import contextmanager
from pathlib import Path
from typing import Self

from harness_core.errors import HarnessError

DIR = os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW


@contextmanager
def directory(path: Path, *, owned: bool = False) -> Generator[int]:
    """Open each component relative to the preceding handle. Never follow a parent link."""
    fd = os.open("/", DIR)
    try:
        for component in path.absolute().parts[1:]:
            if component == "..":
                raise HarnessError("skill_tree_path")
            child = os.open(component, DIR, dir_fd=fd)
            os.close(fd)
            fd = child
            if owned and os.fstat(fd).st_uid not in (0, os.geteuid()):
                raise HarnessError("skill_tree_owner")
        yield fd
    finally:
        os.close(fd)


def key(info: os.stat_result) -> tuple[int, ...]:
    return info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_dev, info.st_ino


def valid_path(rel: str) -> bool:
    return (
        all(part not in ("", ".", "..") for part in rel.split("/"))
        and "\\" not in rel
        and ":" not in rel
        and rel.isprintable()
        and unicodedata.normalize("NFC", rel) == rel
    )


def leftover(name: str, mode: int) -> bool:
    """Only these ordinary checkout artifacts are outside the skill inventory."""
    if stat.S_ISDIR(mode):
        return name == "__pycache__"
    return stat.S_ISREG(mode) and (
        name in {".DS_Store", "Thumbs.db", "desktop.ini"}
        or name.endswith((".swp", "~", ".pyc", ".pyo", ".pyd"))
    )


class Budget:
    """What a tree may hold before it is certainly larger than a release's inventory."""

    def __init__(self, entries: int, size: int) -> None:
        self.entries = entries
        self.size = size

    @classmethod
    def of(cls, files: Iterable[tuple[str, int]]) -> Self:
        """Allow each listed file, each folder that holds one, and their total bytes."""
        folders: set[str] = set()
        count = size = 0
        for rel, length in files:
            count += 1
            size += length
            parts = rel.split("/")[:-1]
            folders.update(
                "/".join(parts[:depth]) for depth in range(1, len(parts) + 1)
            )
        return cls(count + len(folders), size)

    def spend(self, info: os.stat_result) -> None:
        self.entries -= 1
        if self.entries < 0:
            raise HarnessError("skill_tree_entries")
        if stat.S_ISREG(info.st_mode):
            self.size -= info.st_size
            if self.size < 0:
                raise HarnessError("skill_tree_bytes")


def _names(fd: int, lazy: bool) -> Generator[str]:
    if not lazy:
        # A complete listing first: a caller may remove entries while it iterates.
        yield from os.listdir(fd)
        return
    with os.scandir(fd) as entries:
        for entry in entries:
            yield entry.name


def children(
    fd: int, *, checkout: bool, lazy: bool = False
) -> Generator[tuple[str, os.stat_result]]:
    """``lazy`` reads the folder as it goes, so a walk can stop inside a huge one."""
    for name in _names(fd, lazy):
        info = os.stat(name, dir_fd=fd, follow_symlinks=False)
        if not checkout or not leftover(name, info.st_mode):
            yield name, info


def inventory(
    folder: Path,
    *,
    checkout: bool = False,
    nested_git: list[str] | None = None,
    folders: set[str] | None = None,
    budget: Budget | None = None,
) -> dict[str, os.stat_result]:
    """Include dotfiles, refuse links/special files and ambiguous portable names.

    With a budget the walk stops at the first entry or byte beyond it, however
    large the tree is. Without one it visits every entry.
    """
    result: dict[str, os.stat_result] = {}

    def walk(fd: int, prefix: str) -> None:
        before = os.fstat(fd)
        names: set[str] = set()
        for name, info in children(fd, checkout=checkout, lazy=budget is not None):
            if budget is not None:
                budget.spend(info)
            if name.casefold() in names or not valid_path(name):
                raise HarnessError("skill_tree_path")
            names.add(name.casefold())
            if checkout and name.casefold() == ".git":
                # Never open Git objects. Review still checks the other files,
                # while a manifest build must stop before writing anything.
                if nested_git is None:
                    raise HarnessError("skill_nested_git")
                nested_git.append(prefix + name)
                continue
            if stat.S_ISDIR(info.st_mode):
                if folders is not None:
                    folders.add(prefix + name)
                child = os.open(name, DIR, dir_fd=fd)
                try:
                    walk(child, prefix + name + "/")
                finally:
                    os.close(child)
            elif stat.S_ISREG(info.st_mode):
                result[prefix + name] = info
            else:
                raise HarnessError("skill_tree_type")
        if key(os.fstat(fd)) != key(before):
            raise HarnessError("skill_tree_changed")

    with directory(folder) as root:
        walk(root, "")
    return dict(sorted(result.items()))


def read(
    path: Path, expected: os.stat_result | None = None, *, digest: bool = False
) -> bytes:
    """Hash in a stream on the presence path, without opening a pipe or chasing a link."""
    with directory(path.parent) as parent:
        fd = os.open(
            path.name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=parent
        )
        with os.fdopen(fd, "rb") as source:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise HarnessError("skill_tree_type")
            before = key(expected if expected is not None else info)
            if key(info) != before:
                raise HarnessError("skill_tree_changed")
            data = (
                hashlib.file_digest(source, "sha256").digest()
                if digest
                else source.read()
            )
            if (
                key(os.fstat(fd)) != before
                or key(os.stat(path.name, dir_fd=parent, follow_symlinks=False))
                != before
            ):
                raise HarnessError("skill_tree_changed")
            return data
