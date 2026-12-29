from __future__ import annotations

import errno
import os
import stat
import sys
import tempfile
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from harness_core import _directories
from harness_core.errors import HarnessError


def _check(ok: bool, path: Path) -> None:
    if not ok:
        raise HarnessError("file_identity_changed", paths=[path])


def _name(name: str) -> str:
    if name in ("", ".", "..") or "/" in name or "\x00" in name:
        raise HarnessError("file_path_invalid")
    return name


@dataclass(frozen=True)
class LinkFolder:
    parent: os.stat_result
    directory: os.stat_result
    mirrors: dict[str, os.stat_result]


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
        try:
            boundary = root.resolve(strict=True)
            absolute = path.absolute()
            prefix = boundary if absolute.is_relative_to(boundary) else root.absolute()
            physical = boundary / absolute.relative_to(prefix)
            with _directories.directory(physical) as fd:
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

    def link_folder(self, name: str) -> LinkFolder:
        expected = self.info(name, directory=True)
        if expected is None:
            raise HarnessError("file_identity_changed", paths=[self.path / name])
        fd = os.open(_name(name), _directories.DIR, dir_fd=self.fd)
        try:
            _check(os.path.samestat(expected, os.fstat(fd)), self.path / name)
            mirrors = {
                child: info
                for child, info in _directories.children(fd)
                if stat.S_ISLNK(info.st_mode)
            }
            self.check_folder(name, expected)
            return LinkFolder(os.fstat(self.fd), expected, mirrors)
        finally:
            os.close(fd)

    def remove_link_folder(self, name: str, expected: LinkFolder) -> bool:
        _check(os.path.samestat(expected.parent, os.fstat(self.fd)), self.path)
        self.check_folder(name, expected.directory)
        fd = os.open(_name(name), _directories.DIR, dir_fd=self.fd)
        try:
            path = self.path / name
            _check(os.path.samestat(expected.directory, os.fstat(fd)), path)
            current = dict(_directories.children(fd))
            if current.keys() != expected.mirrors.keys() or any(
                not stat.S_ISLNK(info.st_mode)
                or _directories.key(info) != _directories.key(expected.mirrors[child])
                for child, info in current.items()
            ):
                return False
            folder = SafeDir(path, fd)
            for child, original in expected.mirrors.items():
                self.check_folder(name, expected.directory)
                folder.remove_link(child, original)
            self.remove_empty(name, expected.directory)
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

    def remove_tree(
        self,
        name: str,
        expected: os.stat_result,
        *,
        stage: bool = False,
        shut: bool = False,
    ) -> None:
        _name(name)
        if stage:
            try:
                found = os.stat(name, dir_fd=self.fd, follow_symlinks=False)
            except FileNotFoundError:
                return
            if not stat.S_ISDIR(found.st_mode):
                raise NotADirectoryError(
                    errno.ENOTDIR, "stage is not a directory", name
                )
        stack: list[
            tuple[SafeDir, os.stat_result, Generator[tuple[str, os.stat_result]]]
        ] = []

        def descend(parent: SafeDir, child: str, original: os.stat_result) -> None:
            parent.check_folder(child, original)
            path = parent.path / child
            try:
                fd = os.open(child, _directories.DIR, dir_fd=parent.fd)
            except PermissionError:
                if not shut:
                    raise
                _check(original.st_dev == expected.st_dev, path)
                _let_in(parent, child, original)
                fd = os.open(child, _directories.DIR, dir_fd=parent.fd)
            try:
                info = os.fstat(fd)
                _check(
                    os.path.samestat(original, info)
                    and info.st_dev == expected.st_dev
                    and info.st_uid == os.geteuid(),
                    path,
                )
                if stage and info.st_mode & 0o700 != 0o700:
                    parent.check_folder(child, original)
                    os.fchmod(fd, stat.S_IMODE(info.st_mode) | 0o700)
                stack.append((SafeDir(path, fd), original, _directories.children(fd)))
            except BaseException:
                os.close(fd)
                raise

        try:
            descend(self, name, expected)
            while stack:
                folder, original, entries = stack[-1]
                parent = stack[-2][0] if len(stack) > 1 else self
                entry = next(entries, None)
                if entry is None:
                    parent.remove_empty(folder.path.name, original)
                    stack.pop()
                    os.close(folder.fd)
                    continue
                parent.check_folder(folder.path.name, original)
                child, observed = entry
                if stat.S_ISDIR(observed.st_mode):
                    descend(folder, child, observed)
                else:
                    current = os.stat(child, dir_fd=folder.fd, follow_symlinks=False)
                    _check(os.path.samestat(observed, current), folder.path / child)
                    os.unlink(child, dir_fd=folder.fd)
        finally:
            while stack:
                os.close(stack.pop()[0].fd)

    def remove_file(
        self,
        name: str,
        expected: os.stat_result,
        *,
        published: str | Path | None = None,
    ) -> None:
        current = os.stat(_name(name), dir_fd=self.fd, follow_symlinks=False)
        path = self.path / name
        _check(
            stat.S_ISREG(current.st_mode)
            and current.st_uid == os.geteuid()
            and os.path.samestat(current, expected),
            path,
        )
        if current.st_nlink != 1:
            elsewhere = isinstance(published, Path) and published.is_absolute()
            _check(
                current.st_nlink == 2
                and published is not None
                and published not in (name, path)
                and os.path.samestat(
                    current,
                    os.stat(
                        published if elsewhere else _name(str(published)),
                        dir_fd=self.fd,
                        follow_symlinks=False,
                    ),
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

    def overwrite(self, name: str, expected: os.stat_result, data: bytes) -> None:
        from harness_core import files

        fd = os.open(
            _name(name), os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=self.fd
        )
        try:
            info = os.fstat(fd)
            _check(
                stat.S_ISREG(info.st_mode)
                and info.st_nlink == 1
                and info.st_uid == os.geteuid()
                and _directories.key(info) == _directories.key(expected),
                self.path / name,
            )
            files.write_all(fd, data)
            os.ftruncate(fd, len(data))
            os.fsync(fd)
        finally:
            os.close(fd)


def _let_in(parent: SafeDir, child: str, original: os.stat_result) -> None:
    if sys.platform != "linux":
        os.chmod(child, 0o700, dir_fd=parent.fd, follow_symlinks=False)
        return
    held = os.open(child, _directories.DIR | os.O_PATH, dir_fd=parent.fd)
    try:
        info = os.fstat(held)
        mine = os.path.samestat(original, info) and info.st_uid == os.geteuid()
        _check(mine, parent.path / child)
        os.chmod(f"/proc/self/fd/{held}", 0o700)
    finally:
        os.close(held)


def owned_tree(
    path: Path, *, root: Path, expected: os.stat_result | None = None
) -> None:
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
    base = parent or Path(tempfile.gettempdir())
    with SafeDir.open(base, root=base) as owner:
        path = Path(tempfile.mkdtemp(prefix=prefix, dir=owner.path))
        created = None
        admitted = False
        try:
            created = owner.info(path.name, directory=True)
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
    path: Path
    root: Path
    parent: os.stat_result
    file: os.stat_result

    def apply(self) -> None:
        with SafeDir.open(
            self.path.parent, root=self.root, expected=self.parent
        ) as area:
            current = area.info(self.path.name)
            _check(
                current is not None
                and _directories.key(current) == _directories.key(self.file),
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
