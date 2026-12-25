"""Say of one note that it no longer holds, and take that back.

No note is moved, changed or deleted. What is kept is one empty file for each version of a note that somebody retired, in
`folders.MARKS` below the notes. Its name is the digest of the note's path and of everything in it. So it is about exactly
what somebody retired: a note that is saved again says something else and is current again. To take it back the harness
removes its own empty file, and nothing else.

Whoever loses such a file sees a note too many, never one too few.
"""

import contextlib
import hashlib
import os
import re
import secrets
import stat
from collections.abc import Sequence
from pathlib import Path
from typing import Final

from harness_core import paths
from harness_core.errors import HarnessError
from harness_core.memory import folders, notes, sharing, stores

_TAKEN: Final = re.compile(r"[0-9a-f]{64}\.[0-9a-f]{16}")
"""A mark that somebody took back, by the name it has until it is deleted. It is no mark any more."""


def mark(rel: str, sha: str) -> str:
    """The name of the file that says: this note, with this content, is retired."""
    return hashlib.sha256(os.fsencode(rel) + b"\0" + sha.encode()).hexdigest()


def put(store: stores.Store, rel: str, sha: str) -> bool:
    """Retire this version. ``False`` if it was retired already, by whomever."""
    with folders.opened(store) as top, folders.marks(top) as where:
        try:
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
            os.close(os.open(mark(rel, sha), flags, 0o600, dir_fd=where))
        except FileExistsError:
            return False
        os.fsync(where)
    return True


def take(store: stores.Store, rel: str, sha: str) -> bool:
    """Take that back. ``False`` if it was not retired, or if somebody else took it back first.

    Whoever gives the mark another name is the one. The deletion does not tell: macOS lets several callers delete one file.
    A command that is killed in between leaves its renamed file, and the next one that takes something back deletes it."""
    name = mark(rel, sha)
    with (
        folders.opened(store) as top,
        folders.below(top, f"{folders.AREA}/{folders.MARKS}") as where,
    ):
        if where is None:
            return False
        try:
            if not _empty(where, name):
                raise HarnessError("memory_mark_not_ours")
            mine = f"{name}.{secrets.token_hex(8)}"
            os.rename(name, mine, src_dir_fd=where, dst_dir_fd=where)
        except FileNotFoundError:
            return False
        for taken in filter(_TAKEN.fullmatch, os.listdir(where)):
            with contextlib.suppress(FileNotFoundError):
                if _empty(where, taken):
                    # harness: allow-private-unlink The harness's own mark. It is empty, and the note it is about stays.
                    os.unlink(taken, dir_fd=where)
        os.fsync(where)
    return True


def _empty(where: int, name: str) -> bool:
    """Whether it is as the harness made it."""
    info = os.stat(name, dir_fd=where, follow_symlinks=False)
    return stat.S_ISREG(info.st_mode) and not info.st_size


def inside(
    config: paths.HarnessPaths, store: stores.Store, given: str
) -> tuple[str, folders.File]:
    """A note named the way `find` prints it (its full path), by a path relative to the store, or by its file name with or
    without ``.md``: its path inside the store, and the file. Refuses anything that is not a plain note there. A note that is
    withheld is refused like one that is not there."""

    def refuse(reason: str) -> HarnessError:
        return HarnessError("memory_note_not_found", detail={"reason": reason})

    path = Path(os.path.normpath(given if given.endswith(".md") else given + ".md"))
    if path.is_absolute():
        if not path.is_relative_to(store.folder):
            raise refuse("outside_store")
        path = path.relative_to(store.folder)
    rel = path.as_posix()
    if path.parts[0] == "..":
        raise refuse("outside_store")
    if (
        path.name == notes.INDEX_NAME
        or any(part.startswith(".") for part in path.parts)
        or notes.credential_named(rel)
    ):
        raise refuse("not_a_plain_note")
    with folders.opened(store) as top:
        most = store.rules.max_note_bytes
        try:
            file = folders.read(top, rel, most=most, head=notes.HEAD_BYTES)
        except PermissionError:
            raise refuse("unreadable") from None
    if file is None:
        raise refuse("no_such_note")
    if store.scope == "machine":
        text = file.data.decode("utf-8", errors="replace")
        note = notes.read(text, file=path.name).note
        screen = sharing.screen(config, store)
        if not (file.whole and screen.passes(rel, file.data, note)):
            raise refuse("no_such_note")
    return rel, file


def stands(config: paths.HarnessPaths, store: stores.Store, rel: str, sha: str) -> bool:
    """Whether the note still says exactly this."""
    try:
        return inside(config, store, rel)[1].sha == sha
    except HarnessError:
        return False


def pointing(store: stores.Store, rels: Sequence[str]) -> tuple[int, ...]:
    """The lines of the index file that link to one of these notes. Nobody changes them: whoever keeps the file does."""
    wanted = {*rels, *(Path(rel).stem for rel in rels)}
    with folders.opened(store) as top:
        try:
            most = store.rules.max_note_bytes
            file = folders.read(top, notes.INDEX_NAME, most=most)
        except PermissionError:
            file = None
    if file is None or not wanted:
        return ()
    lines, _ = notes.visible(file.data.decode("utf-8", errors="replace"))
    return tuple(
        number for number, line in enumerate(lines, 1) if wanted & notes.links_in(line)
    )
