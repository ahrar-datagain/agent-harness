"""Shared file walk for release generation, validation and installed skill comparisons."""

import errno
import hashlib
import os
import stat
import unicodedata
from collections.abc import Generator, Iterable, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Literal

from harness_core.errors import HarnessError

DIR = os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW
# The ignored leftovers a bounded walk accepts in one skill's tree before it
# stops: a cache folder, an editor's swap file, a finder file per folder.
# Measured on 22 Dec in this repository's working copy: none in any skill, and
# the largest skill holds 23 entries in all.
LEFTOVERS = 64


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


type Owner = Literal["any", "user", "user_or_root"]
type Why = Literal["name", "missing", "link", "not_folder", "owner", "error"]


class Refused(Exception):
    """A name the walk down did not open: which one and why, as plain facts.

    The caller puts a refusal into its own words. ``why`` is ``name`` for a
    step that is not one plain name, ``missing``, ``link``, ``not_folder`` for
    anything else that is no folder, ``owner``, or ``error`` for any other
    failure of the system. ``error`` is the system's own error where there
    was one.
    """

    def __init__(self, name: str, why: Why, error: OSError | None = None) -> None:
        super().__init__(name, why)
        self.name = name
        self.why: Why = why
        self.error = error

    def plain(self) -> BaseException:
        """The same refusal in the words `directory` uses for it."""
        if self.error is not None:
            return self.error
        return HarnessError(
            "skill_tree_owner" if self.why == "owner" else "skill_tree_path"
        )


def _step(fd: int, name: str, owner: Owner) -> int:
    if name in ("", ".", "..") or "/" in name or "\0" in name:
        raise Refused(name, "name")
    try:
        child = os.open(name, DIR, dir_fd=fd)
    except FileNotFoundError as error:
        raise Refused(name, "missing", error) from None
    except OSError as error:
        if error.errno not in (errno.ELOOP, errno.ENOTDIR):
            raise Refused(name, "error", error) from None
        # One look, and only after the open failed: a link, or something else
        # that is no folder. The systems differ in which error a link gives.
        try:
            found = os.stat(name, dir_fd=fd, follow_symlinks=False)
        except OSError:
            raise Refused(name, "not_folder", error) from None
        why: Why = "link" if stat.S_ISLNK(found.st_mode) else "not_folder"
        raise Refused(name, why, error) from None
    if owner != "any":
        try:
            uid = os.fstat(child).st_uid
        except BaseException:
            os.close(child)
            raise
        if uid != os.geteuid() and (owner == "user" or uid != 0):
            os.close(child)
            raise Refused(name, "owner")
    return child


@contextmanager
def steps(
    fd: int,
    names: Sequence[str],
    *,
    owner: Owner,
    missing: Literal["raise", "none"],
) -> Generator[int | None]:
    """The one walk down: from an open folder, each name opened below the one before.

    ``fd`` is lent and never closed here. Every name is opened for reading, as
    a folder, without following a link, and held to the owner rule given. The
    folder reached is yielded and closed afterwards; with no names that is the
    lent folder itself. A name that is not opened raises `Refused`, except
    that a missing one yields None where the caller asks for that.
    """
    current = fd
    try:
        for name in names:
            try:
                child = _step(current, name, owner)
            except Refused as refusal:
                if refusal.why != "missing" or missing == "raise":
                    raise
                yield None
                return
            if current != fd:
                os.close(current)
            current = child
        yield current
    finally:
        if current != fd:
            os.close(current)


@contextmanager
def below(fd: int, names: Sequence[str], *, owned: bool = False) -> Generator[int]:
    """Open the folder reached from an open folder by these names, following no link.

    The start is whatever the caller has already made sure of, so nothing is
    looked up from the root again. ``owned`` holds every name to the rule
    `directory` uses: the user's or root's. Raises `Refused`.
    """
    rule: Owner = "user_or_root" if owned else "any"
    with steps(fd, names, owner=rule, missing="raise") as leaf:
        assert leaf is not None
        yield leaf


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


def allowance(paths: Iterable[str]) -> int:
    """The entries of a tree that holds exactly these files: each file and each folder above one."""
    folders: set[str] = set()
    count = 0
    for rel in paths:
        count += 1
        parts = rel.split("/")[:-1]
        folders.update("/".join(parts[:depth]) for depth in range(1, len(parts) + 1))
    return count + len(folders)


def _listed_type(entry: os.DirEntry[str]) -> int:
    """An entry's type as the listing gives it, in the form `leftover` reads."""
    if entry.is_dir(follow_symlinks=False):
        return stat.S_IFDIR
    if entry.is_file(follow_symlinks=False):
        return stat.S_IFREG
    return 0


def children(
    fd: int, *, checkout: bool, lazy: bool = False, spare: list[int] | None = None
) -> Generator[tuple[str, os.stat_result]]:
    """``lazy`` reads the folder as it goes, so a walk can stop inside a huge one.

    A lazy walk judges a leftover by its name and listed type before it looks
    at the entry, and ``spare`` holds how many more leftovers the caller
    accepts in all. Beyond that it stops (``skill_tree_leftovers``), so its work
    follows what the caller expects and never what happens to lie in a folder.
    """
    if not lazy:
        # A complete listing first: a caller may remove entries while it iterates.
        for name in os.listdir(fd):
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if not checkout or not leftover(name, info.st_mode):
                yield name, info
        return
    with os.scandir(fd) as entries:
        for entry in entries:
            if checkout and leftover(entry.name, _listed_type(entry)):
                if spare is not None:
                    spare[0] -= 1
                    if spare[0] < 0:
                        raise HarnessError("skill_tree_leftovers")
                continue
            yield entry.name, os.stat(entry.name, dir_fd=fd, follow_symlinks=False)


def inventory(
    folder: Path,
    *,
    checkout: bool = False,
    nested_git: list[str] | None = None,
    folders: set[str] | None = None,
    limit: int | None = None,
    at: int | None = None,
) -> dict[str, os.stat_result]:
    """Include dotfiles, refuse links/special files and ambiguous portable names.

    With a limit the walk stops at the first entry beyond it, however large the
    tree is, and at the first ignored leftover beyond `LEFTOVERS`. Without one
    it visits every entry. With ``at`` the tree is the folder that is already
    open there, and ``folder`` is not looked up.
    """
    result: dict[str, os.stat_result] = {}
    remaining = limit
    spare = [LEFTOVERS] if limit is not None else None

    def walk(fd: int, prefix: str) -> None:
        nonlocal remaining
        before = os.fstat(fd)
        names: set[str] = set()
        for name, info in children(
            fd, checkout=checkout, lazy=limit is not None, spare=spare
        ):
            if remaining is not None:
                remaining -= 1
                if remaining < 0:
                    raise HarnessError("skill_tree_entries")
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

    if at is not None:
        walk(at, "")
    else:
        with directory(folder) as root:
            walk(root, "")
    return dict(sorted(result.items()))


def read(
    path: Path,
    expected: os.stat_result | None = None,
    *,
    digest: bool = False,
    at: int | None = None,
) -> bytes:
    """Hash in a stream on the presence path, without opening a pipe or chasing a link.

    With ``at``, ``path`` is read below the folder that is already open there
    and nothing is looked up from the root.
    """
    if at is None:
        with directory(path.parent) as parent:
            return _read(parent, path.name, expected, digest)
    try:
        with below(at, path.parent.parts) as parent:
            return _read(parent, path.name, expected, digest)
    except Refused as refusal:
        raise refusal.plain() from None


def _read(
    parent: int, name: str, expected: os.stat_result | None, digest: bool
) -> bytes:
    fd = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=parent)
    with os.fdopen(fd, "rb") as source:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise HarnessError("skill_tree_type")
        before = key(expected if expected is not None else info)
        if key(info) != before:
            raise HarnessError("skill_tree_changed")
        data = (
            hashlib.file_digest(source, "sha256").digest() if digest else source.read()
        )
        if (
            key(os.fstat(fd)) != before
            or key(os.stat(name, dir_fd=parent, follow_symlinks=False)) != before
        ):
            raise HarnessError("skill_tree_changed")
        return data
