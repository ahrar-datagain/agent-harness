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


MOST: Final = 200
_FILE_MOST: Final = 4096


class Record(NamedTuple):
    by: str = ""
    environment: str = ""
    thread: str = ""
    machine: str = ""
    why: str = ""

    @property
    def said(self) -> str:
        by = "a person at a terminal" if self.by == "shell" else self.by
        out = f" by {by}" if by else ""
        out += f" on {self.machine}" if self.machine else ""
        return out + (f", because: {self.why}" if self.why else "")


def record(said: object) -> Record | None:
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
    if not text or text != text.strip() or not text.isprintable() or len(text) > MOST:
        raise HarnessError("memory_reason_invalid", detail={"max": MOST})
    if notes.credential_lines(text):
        raise HarnessError("memory_reason_has_credential")
    return text


def mark(rel: str, sha: str) -> str:
    return hashlib.sha256(os.fsencode(rel) + b"\0" + sha.encode()).hexdigest()


def text(said: Record) -> bytes:
    return json.dumps(said._asdict(), ensure_ascii=False).encode()


def put(store: stores.Store, rel: str, sha: str, said: Record | None = None) -> bool:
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
                os.unlink(fresh, dir_fd=where)
        os.fsync(where)
    return True


def write(fd: int, said: Record) -> None:
    try:
        files.write_all(fd, text(said))
        os.fsync(fd)
    finally:
        os.close(fd)


def read(top: int, name: str) -> Record:
    with (
        contextlib.suppress(FileNotFoundError),
        folders.below(top, f"{folders.AREA}/{folders.MARKS}") as where,
    ):
        return (where is not None and _read(where, name)) or Record()
    return Record()


def _read(where: int, name: str) -> Record | None:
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
                    os.unlink(taken, dir_fd=where)
        os.fsync(where)
    return True


def inside(
    config: paths.HarnessPaths, store: stores.Store, given: str
) -> tuple[str, folders.File]:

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
    try:
        return inside(config, store, rel)[1].sha == sha
    except HarnessError:
        return False


def pointing(store: stores.Store, rels: Sequence[str]) -> tuple[int, ...]:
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
