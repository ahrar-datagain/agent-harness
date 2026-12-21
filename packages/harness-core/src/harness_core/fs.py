"""Pin a trusted directory and address children by a single name, never a resolved input path."""

from __future__ import annotations

import os
import shutil
import stat
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from harness_core import files
from harness_core.errors import HarnessError
from harness_core.skills import tree


def _check(ok: bool, path: Path) -> None:
    if not ok:
        raise HarnessError("file_identity_changed", paths=[path])


def _name(name: str) -> str:
    if name in ("", ".", "..") or "/" in name or "\x00" in name:
        raise HarnessError("file_path_invalid")
    return name


@dataclass(frozen=True)
class SafeDir:
    path: Path
    fd: int

    @classmethod
    @contextmanager
    def open(
        cls,
        path: Path,
        *,
        root: Path,
        expected: os.stat_result | None = None,
    ) -> Generator[SafeDir]:
        """Resolve only a registered boundary, then open descendants without following links."""
        try:
            boundary = root.resolve(strict=True)
            absolute = path.absolute()
            # Either spelling can enter the registered boundary. No descendant
            # is resolved, including a link that leads back into the same tree.
            prefix = boundary if absolute.is_relative_to(boundary) else root.absolute()
            physical = boundary / absolute.relative_to(prefix)
            with tree.directory(physical) as fd:
                if expected is not None:
                    _check(os.path.samestat(expected, os.fstat(fd)), path)
                yield cls(physical, fd)
        except (OSError, ValueError) as exc:
            raise HarnessError(
                "file_operation_failed",
                paths=[path],
                detail={"reason": type(exc).__name__},
            ) from None

    def info(self, name: str, *, directory: bool = False) -> os.stat_result | None:
        """A missing entry is already absent. Aliases, non-owned and special files fail."""
        try:
            info = os.stat(_name(name), dir_fd=self.fd, follow_symlinks=False)
        except FileNotFoundError:
            return None
        kind = (
            stat.S_ISDIR(info.st_mode)
            if directory
            else stat.S_ISREG(info.st_mode) and info.st_nlink == 1
        )
        _check(kind and info.st_uid == os.geteuid(), self.path / name)
        return info

    def remove_link_folder(self, name: str) -> bool:
        """Remove only the inspected directory and its original mirror links."""
        expected = self.info(name, directory=True)
        if expected is None:
            return False
        fd = os.open(_name(name), tree.DIR, dir_fd=self.fd)
        try:
            path = self.path / name
            _check(os.path.samestat(expected, os.fstat(fd)), path)
            mirrors = dict(tree.children(fd, checkout=False))
            if any(not stat.S_ISLNK(item.st_mode) for item in mirrors.values()):
                return False
            for child, original in mirrors.items():
                target = os.stat(_name(child), dir_fd=fd, follow_symlinks=False)
                _check(
                    stat.S_ISLNK(target.st_mode) and os.path.samestat(original, target),
                    path / child,
                )
                self._same_folder(name, expected)
                os.unlink(child, dir_fd=fd)
            self._same_folder(name, expected)
            os.rmdir(name, dir_fd=self.fd)
            return True
        finally:
            os.close(fd)

    def _same_folder(self, name: str, expected: os.stat_result) -> None:
        current = self.info(name, directory=True)
        _check(
            current is not None and os.path.samestat(current, expected),
            self.path / name,
        )

    def remove_tree(self, name: str, expected: os.stat_result) -> None:
        self._same_folder(name, expected)
        _check(shutil.rmtree.avoids_symlink_attacks, self.path / name)
        shutil.rmtree(_name(name), dir_fd=self.fd)

    def unlink(self, name: str, expected: os.stat_result) -> None:
        current = self.info(name)
        _check(
            current is not None and os.path.samestat(current, expected),
            self.path / name,
        )
        os.unlink(_name(name), dir_fd=self.fd)

    def write_new(self, name: str, data: bytes) -> None:
        with os.fdopen(
            os.open(
                _name(name),
                os.O_WRONLY | os.O_NOFOLLOW | os.O_CREAT | os.O_EXCL,
                0o600,
                dir_fd=self.fd,
            ),
            "wb",
        ) as stream:
            stream.write(data)

    def overwrite(self, name: str, expected: os.stat_result, data: bytes) -> None:
        """Open without truncation. Verify identity before changing even one byte."""
        fd = os.open(
            _name(name), os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=self.fd
        )
        try:
            info = os.fstat(fd)
            _check(
                stat.S_ISREG(info.st_mode)
                and info.st_nlink == 1
                and info.st_uid == os.geteuid()
                and tree.key(info) == tree.key(expected),
                self.path / name,
            )
            files.write_all(fd, data)
            os.ftruncate(fd, len(data))
            os.fsync(fd)
        finally:
            os.close(fd)


def owned_tree(
    path: Path, *, root: Path, expected: os.stat_result | None = None
) -> None:
    """Remove only a verified child. Never treat a link to a sibling as a directory."""
    if not os.path.lexists(path):
        return
    with SafeDir.open(path.parent, root=root) as parent:
        info = parent.info(path.name, directory=True)
        if info is not None:
            parent.remove_tree(path.name, expected or info)
