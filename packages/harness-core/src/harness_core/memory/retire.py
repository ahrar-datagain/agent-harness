"""Say of one note that it no longer holds, and take that back.

No note is moved, changed or deleted. What is kept is one small file for each version of a note that somebody retired, in
`folders.MARKS` below the notes. Its name is the digest of the note's path and of everything in it. So it is about exactly
what somebody retired: a note that is saved again says something else and is current again. In it stands who did that, on which
machine and why, so that a wrong one can be found. Those of an older harness are empty. To take it back the harness removes
its own file, and nothing else.

Whoever loses such a file sees a note too many, never one too few.
"""

import contextlib
import hashlib
import json
import os
import re
import secrets
import stat
from collections.abc import Sequence
from pathlib import Path
from typing import Final, NamedTuple, cast

from harness_core import files, neighbours, paths
from harness_core.errors import HarnessError
from harness_core.memory import folders, notes, sharing, stores

_TAKEN: Final = re.compile(r"[0-9a-f]{64}\.[0-9a-f]{16}")
"""A mark that somebody took back, by the name it has until it is deleted. It is no mark any more."""


MOST: Final = 200
"""So many characters may a reason have."""
_FILE_MOST: Final = 4096


class Record(NamedTuple):
    """Who has retired a note, and why. When is the time of the file. All of it is empty where nobody wrote it down."""

    by: str = ""
    """The program, as `stores.caller` calls it."""
    environment: str = ""
    thread: str = ""
    """The address of a thread of T3."""
    machine: str = ""
    why: str = ""

    @property
    def said(self) -> str:
        """All but the address, for the end of a sentence."""
        by = "a person at a terminal" if self.by == "shell" else self.by
        out = f" by {by}" if by else ""
        out += f" on {self.machine}" if self.machine else ""
        return out + (f", because: {self.why}" if self.why else "")


def record(said: object) -> Record | None:
    """What a file or another machine says of it, made fit for a line. None if that is something else."""
    if not isinstance(said, dict):
        return None
    row = cast(dict[str, object], said)
    texts = [row.get(key) for key in Record._fields]
    if not all(isinstance(one, str) and len(one) <= 2 * MOST for one in texts):
        return None
    found = Record(*(notes.plain(str(one)) for one in texts))
    if not all(map(neighbours.ADDRESS.fullmatch, (found.environment, found.thread))):
        found = found._replace(environment="", thread="")
    return found


def reason(text: str) -> str:
    """Refuse a reason that could not be shown in a line. It is read by every agent that finds the note."""
    if not text or text != text.strip() or not text.isprintable() or len(text) > MOST:
        raise HarnessError("memory_reason_invalid", detail={"max": MOST})
    if notes.credential_lines(text):
        raise HarnessError("memory_reason_has_credential")
    return text


def mark(rel: str, sha: str) -> str:
    """The name of the file that says: this note, with this content, is retired."""
    return hashlib.sha256(os.fsencode(rel) + b"\0" + sha.encode()).hexdigest()


def text(said: Record) -> bytes:
    return json.dumps(said._asdict(), ensure_ascii=False).encode()


def put(store: stores.Store, rel: str, sha: str, said: Record | None = None) -> bool:
    """Retire this version. ``False`` if it was retired already, by whomever. Of several at once one wins, and what stands in
    the file is all from that one. It is written under another name first. Whoever takes a mark back at this moment looks at its
    own name, and never at that one."""
    name = mark(rel, sha)
    fresh = f".{name}.{secrets.token_hex(8)}"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
    with folders.opened(store) as top, folders.marks(top) as where:
        try:
            write(os.open(fresh, flags, 0o600, dir_fd=where), said or Record())
            os.link(fresh, name, src_dir_fd=where, dst_dir_fd=where)
        except FileExistsError:
            return False
        finally:
            with contextlib.suppress(FileNotFoundError):
                # harness: allow-private-unlink The harness's own file, which only this call knows.
                os.unlink(fresh, dir_fd=where)
        os.fsync(where)
    return True


def write(fd: int, said: Record) -> None:
    """Fill the file of a mark, so that it is there after a power cut too, and close it."""
    try:
        files.write_all(fd, text(said))
        os.fsync(fd)
    finally:
        os.close(fd)


def read(top: int, name: str) -> Record:
    """What stands in a mark. Nothing, if somebody else has written there: the note is retired all the same."""
    with (
        contextlib.suppress(FileNotFoundError),
        folders.below(top, f"{folders.AREA}/{folders.MARKS}") as where,
    ):
        return (where is not None and _read(where, name)) or Record()
    return Record()


def _read(where: int, name: str) -> Record | None:
    """The mark of this name. None if the harness has not made it so. Raises `FileNotFoundError` if there is none.

    It is opened once, and all that is said is about that file: while others retire and take back, the same name can be another
    file a moment later. An older harness made it empty."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
    try:
        fd = os.open(name, flags, dir_fd=where)
    except FileNotFoundError:
        raise
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        said = os.read(fd, _FILE_MOST)
        return record(json.loads(said)) if said else Record()
    except OSError, ValueError:
        return None
    finally:
        os.close(fd)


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
            if _read(where, name) is None:
                raise HarnessError("memory_mark_not_ours")
            mine = f"{name}.{secrets.token_hex(8)}"
            os.rename(name, mine, src_dir_fd=where, dst_dir_fd=where)
        except FileNotFoundError:
            return False
        for taken in filter(_TAKEN.fullmatch, os.listdir(where)):
            with contextlib.suppress(FileNotFoundError):
                if _read(where, taken) is not None:
                    # harness: allow-private-unlink The harness's own mark. The note it is about stays.
                    os.unlink(taken, dir_fd=where)
        os.fsync(where)
    return True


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
        if not path.is_relative_to(store.path):
            raise refuse("outside_store")
        path = path.relative_to(store.path)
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
