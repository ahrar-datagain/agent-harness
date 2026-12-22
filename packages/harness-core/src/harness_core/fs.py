"""Pin a trusted directory and address children by a single name, never a resolved input path."""

from __future__ import annotations

import os
import shutil
import stat
import tempfile
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from harness_core.errors import HarnessError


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
        from harness_core.skills import tree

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
        from harness_core.skills import tree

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
            folder = SafeDir(path, fd)
            for child, original in mirrors.items():
                self.check_folder(name, expected)
                folder.remove_link(child, original)
            self.remove_empty(name, expected)
            return True
        finally:
            os.close(fd)

    def check_folder(self, name: str, expected: os.stat_result) -> None:
        current = self.info(name, directory=True)
        _check(
            current is not None and os.path.samestat(current, expected),
            self.path / name,
        )

    def remove_empty(self, name: str, expected: os.stat_result) -> None:
        self.check_folder(name, expected)
        os.rmdir(_name(name), dir_fd=self.fd)

    def remove_tree(self, name: str, expected: os.stat_result) -> None:
        """Empty the folder through its own handle. Its name goes last, and only while it is still that folder's.

        A folder that takes the name at any moment keeps its contents. Only an empty one could
        go with the name, because no call removes a directory by its handle.
        """
        from harness_core.skills import tree

        _check(shutil.rmtree.avoids_symlink_attacks, self.path / name)
        self.check_folder(name, expected)
        fd = os.open(_name(name), tree.DIR, dir_fd=self.fd)
        try:
            _check(os.path.samestat(expected, os.fstat(fd)), self.path / name)
            with os.scandir(fd) as entries:
                children = [(e.name, e.is_dir(follow_symlinks=False)) for e in entries]
            for child, folder in children:
                if folder:
                    shutil.rmtree(child, dir_fd=fd)
                else:
                    os.unlink(child, dir_fd=fd)
        finally:
            os.close(fd)
        self.remove_empty(name, expected)

    def remove_file(
        self, name: str, expected: os.stat_result, *, published: str | None = None
    ) -> None:
        """Only atomic publication may leave two names for the same temporary file."""
        current = os.stat(_name(name), dir_fd=self.fd, follow_symlinks=False)
        path = self.path / name
        _check(
            stat.S_ISREG(current.st_mode)
            and current.st_uid == os.geteuid()
            and os.path.samestat(current, expected),
            path,
        )
        if current.st_nlink != 1:
            _check(
                current.st_nlink == 2
                and published is not None
                and published != name
                and os.path.samestat(
                    current,
                    os.stat(_name(published), dir_fd=self.fd, follow_symlinks=False),
                ),
                path,
            )
        os.unlink(name, dir_fd=self.fd)

    def remove_link(self, name: str, expected: os.stat_result) -> None:
        current = os.stat(_name(name), dir_fd=self.fd, follow_symlinks=False)
        _check(
            stat.S_ISLNK(current.st_mode) and os.path.samestat(current, expected),
            self.path / name,
        )
        os.unlink(name, dir_fd=self.fd)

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
        from harness_core import files
        from harness_core.skills import tree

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


@contextmanager
def temporary_area(
    prefix: str, *, parent: Path | None = None, recursive: bool = False
) -> Generator[SafeDir]:
    """Keep the original parent open until a private, per-operation folder is retired."""
    base = parent or Path(tempfile.gettempdir())
    with SafeDir.open(base, root=base) as owner:
        path = Path(tempfile.mkdtemp(prefix=prefix, dir=owner.path))
        created = None
        admitted = False
        try:
            created = owner.info(path.name, directory=True)
            # A setgid parent can pass its group and setgid bit to private children.
            if created is None or created.st_mode & 0o777 != 0o700:
                raise HarnessError("file_identity_changed", paths=[path])
            with SafeDir.open(path, root=owner.path, expected=created) as area:
                admitted = True
                yield area
        finally:
            if created is not None:
                if recursive and admitted:
                    owner.remove_tree(path.name, created)
                else:
                    owner.remove_empty(path.name, created)


@dataclass(frozen=True)
class FileRemoval:
    """Retain the checked policy's parent and file identities across hook exchanges."""

    path: Path
    root: Path
    parent: os.stat_result
    file: os.stat_result

    def apply(self) -> None:
        from harness_core.skills import tree

        with SafeDir.open(
            self.path.parent, root=self.root, expected=self.parent
        ) as area:
            current = area.info(self.path.name)
            _check(
                current is not None and tree.key(current) == tree.key(self.file),
                self.path,
            )
            area.remove_file(self.path.name, self.file)


def plan_removal(path: Path, *, root: Path) -> FileRemoval | None:
    if not os.path.lexists(path):
        return None
    with SafeDir.open(path.parent, root=root) as parent:
        if info := parent.info(path.name):
            return FileRemoval(path, root, os.fstat(parent.fd), info)
    return None
