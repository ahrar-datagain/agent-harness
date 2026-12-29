import errno
import os
import stat
import sys
from collections.abc import Generator, Sequence
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Literal

from harness_core.errors import HarnessError

DIR = os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW
_SEARCH = DIR | os.O_PATH if sys.platform == "linux" else DIR


type Owner = Literal["any", "user", "user_or_root"]
type Why = Literal["name", "missing", "link", "not_folder", "owner", "error"]


class Refused(Exception):
    def __init__(self, name: str, why: Why, error: OSError | None = None) -> None:
        super().__init__(name, why)
        self.name = name
        self.why: Why = why
        self.error = error
        self.depth = 0

    def plain(self) -> BaseException:
        if self.error is not None:
            return self.error
        return HarnessError(
            "skill_tree_owner" if self.why == "owner" else "skill_tree_path"
        )


def open_folder(name: str, *, fd: int | None, owner: Owner, search: bool) -> int:
    if "\0" in name or (fd is not None and (name in ("", ".", "..") or "/" in name)):
        raise Refused(name, "name")
    try:
        child = os.open(name, _SEARCH if search else DIR, dir_fd=fd)
    except FileNotFoundError as error:
        raise Refused(name, "missing", error) from None
    except OSError as error:
        if error.errno not in (errno.ELOOP, errno.ENOTDIR):
            raise Refused(name, "error", error) from None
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
    current = fd
    try:
        for depth, name in enumerate(names, 1):
            try:
                child = open_folder(
                    name, fd=current, owner=owner, search=depth < len(names)
                )
            except Refused as refusal:
                if refusal.why == "missing" and missing == "none":
                    if current != fd:
                        previous, current = current, fd
                        os.close(previous)
                    yield None
                    return
                if (
                    sys.platform == "linux"
                    and isinstance(refusal.error, PermissionError)
                    and not os.access(".", os.X_OK, dir_fd=current, effective_ids=True)
                ):
                    depth -= 1
                    if depth:
                        denied = names[depth - 1]
                        refusal.error.filename = denied
                        refusal = Refused(denied, "error", refusal.error)
                refusal.depth = depth
                raise refusal from None
            previous, current = current, child
            if previous != fd:
                os.close(previous)
        yield current
    finally:
        if current != fd:
            os.close(current)


@contextmanager
def below(fd: int, names: Sequence[str], *, owned: bool = False) -> Generator[int]:
    rule: Owner = "user_or_root" if owned else "any"
    with steps(fd, names, owner=rule, missing="raise") as leaf:
        assert leaf is not None
        yield leaf


def key(info: os.stat_result) -> tuple[int, ...]:
    return info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_dev, info.st_ino


def children(fd: int) -> Generator[tuple[str, os.stat_result]]:
    for name in os.listdir(fd):
        yield name, os.stat(name, dir_fd=fd, follow_symlinks=False)


def open_path(
    stack: ExitStack,
    names: Sequence[str],
    *,
    base: Path | None,
    owner: Owner,
    missing: Literal["raise", "none"],
) -> int | None:
    try:
        anchor = open_folder(
            "/" if base is None else str(base),
            fd=None,
            owner="any" if base is None else owner,
            search=bool(names),
        )
    except Refused as refusal:
        if refusal.why == "missing" and missing == "none":
            return None
        raise
    if not names:
        stack.callback(os.close, anchor)
        return anchor
    try:
        return stack.enter_context(steps(anchor, names, owner=owner, missing=missing))
    finally:
        os.close(anchor)


@contextmanager
def directory(path: Path, *, owned: bool = False) -> Generator[int]:
    with ExitStack() as stack:
        try:
            leaf = open_path(
                stack,
                path.absolute().parts[1:],
                base=None,
                owner="user_or_root" if owned else "any",
                missing="raise",
            )
        except Refused as refusal:
            raise refusal.plain() from None
        assert leaf is not None
        yield leaf
