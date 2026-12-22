"""Open a directory by name under a held parent, preserving the caller's ownership rule."""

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
# O_PATH alone with O_NOFOLLOW could open a link itself. Keep O_DIRECTORY.
_SEARCH = DIR | os.O_PATH if sys.platform == "linux" else DIR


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
        # Number of names through the failed step, zero for the anchor.
        self.depth = 0

    def plain(self) -> BaseException:
        """The same refusal in the words `directory` uses for it."""
        if self.error is not None:
            return self.error
        return HarnessError(
            "skill_tree_owner" if self.why == "owner" else "skill_tree_path"
        )


def open_folder(name: str, *, fd: int | None, owner: Owner, search: bool) -> int:
    """Open an anchor by path or one plain child of an already open directory."""
    if "\0" in name or (fd is not None and (name in ("", ".", "..") or "/" in name)):
        raise Refused(name, "name")
    try:
        child = os.open(name, _SEARCH if search else DIR, dir_fd=fd)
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

    The caller retains ``fd``. Search through ancestors without following a link,
    checking each owner as requested. Yield a readable directory and close it
    afterwards. An empty walk lends the original descriptor back unchanged.
    A name that is not opened raises `Refused`, except
    that a missing one yields None where the caller asks for that.
    """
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
                # Linux defers checking search permission until the next open.
                # Preserve the component that actually denied access.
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


def children(fd: int) -> Generator[tuple[str, os.stat_result]]:
    """List names before yielding entries, as a caller may remove them while iterating."""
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
    """Register only the terminal with the caller. A supplied base itself must pass the owner rule."""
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
    """Walk down from the root, reporting raw system errors and skill ownership errors."""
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
