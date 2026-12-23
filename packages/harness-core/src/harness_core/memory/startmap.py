"""The start map: a short generated file that tells a session how to ask for notes, in place of a hand-kept index.

Claude Code loads the first lines of ``MEMORY.md`` when a session starts. A hand-kept one has to list every note
to be useful, so it grows until it is cut off, and someone has to keep it. The map says how to ask and record,
how many notes there are, and names as many notes as fit in the workspace's byte budget (`[memory] map_bytes`):
notes about the person first, then the lists that lead to the most notes, then the newest standing notes.

It is written only where the workspace opted in (``generated_map = true``) and only when its text differs from what is
there. `follow` brings it up to date after a command, and only while it is exactly as it was generated. Claude Code tells
its sessions to add a line to ``MEMORY.md``, so a map gets edited too: it is then left alone, and that is said. `write`
is for whoever asks for the map: it takes the place of any file.

No file is ever deleted, overwritten or copied. The new map is written beside the notes, in the harness's corner of the
folder, and the two files change places in one step. What stood there is then in that corner, the very file: a program
that still has it open saves into it, and nothing of that is lost. An index kept by hand is in ``.harness/kept/``, every
map in ``.harness/maps/``. `restore` puts the text of the latest index kept by hand back.
"""

import errno
import os
import secrets
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal

from harness_core import files, paths
from harness_core.clock import SYSTEM, Clock, read_ns, utc_stamp
from harness_core.errors import HarnessError
from harness_core.memory import folders, index, notes, record, stores
from harness_core.memory.policy import MemoryPolicy

MAPS: Final = f"{folders.AREA}/maps"
_ENTRY_CHARS: Final = 110
_KINDS: Final = ("user", "feedback", "project", "reference")
_MODE: Final = 0o644
_NO_EXCHANGE: Final = frozenset(
    {errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP, errno.ENOTSUP}
)

type Standing = Literal["generated", "edited", "by_hand", "missing", "unreadable"]


@dataclass(frozen=True)
class Entry:
    rel: str
    name: str
    description: str


def _line(entry: Entry) -> str:
    said = " ".join(entry.description.split())
    if len(said) > _ENTRY_CHARS:
        said = said[: _ENTRY_CHARS - 1] + "…"
    label = entry.name.replace("[", "(").replace("]", ")")
    target = entry.rel if " " not in entry.rel else f"<{entry.rel}>"
    return f"- [{label}]({target})" + (
        f" — {said}" if said and said != entry.name else ""
    )


def compose(
    counts: dict[str, int], newest: str, entries: list[Entry], *, budget: int
) -> tuple[str, int]:
    """The map's text, never over ``budget`` bytes, and how many of ``entries`` it names. The lines that say how
    to ask always fit: the smallest budget a workspace may set is larger than they are."""
    total = sum(counts.values())
    kinds = ", ".join(
        f"{kind} {counts[kind]}"
        for kind in (*_KINDS, notes.UNKNOWN)
        if counts.get(kind)
    )
    head = [
        "# Notes for this project: ask for them",
        "",
        "This file is generated. Record a note instead of a line here: an edited map is no longer kept up to date.",
        "",
        "- Find: `harness memory find WORDS` (also `--path FILE`, `--topic WORDS`, `--archived`).",
        "- Record: `harness memory add --type T --name SLUG --description LINE [--body-file F]`.",
        f"- {total:,} note(s)"
        + (f": {kinds}" if kinds else "")
        + (f". Newest: {newest}." if newest else "."),
    ]
    lines = list(head)
    named = 0
    if entries:
        opening = ["", "## A few to start from", ""]
        closing = "- … and {more:,} more: ask."
        size = len(notes.sealed("\n".join([*lines, *opening]) + "\n").encode())
        body: list[str] = []
        for entry in entries:
            line = _line(entry)
            rest = total - (named + 1)
            reserve = len((closing.format(more=rest) + "\n").encode()) if rest else 0
            if size + len((line + "\n").encode()) + reserve > budget:
                break
            body.append(line)
            size += len((line + "\n").encode())
            named += 1
        if body:
            lines += [*opening, *body]
            if total > named:
                lines.append(closing.format(more=total - named))
    text = notes.sealed("\n".join(lines) + "\n")
    if len(text.encode()) > budget:
        # Only with counts no folder has: said, never cut short and never written over the budget.
        raise HarnessError(
            "memory_map_over_budget",
            detail={"bytes": len(text.encode()), "budget": budget},
        )
    return text, named


def build(cache: index.Index, policy: MemoryPolicy) -> tuple[str, int]:
    """The map for the store ``cache`` is over, from what the cache knows: a fixed number of statements however
    many notes there are, and no note opened."""
    counts, newest, rows = cache.start(limit=max(8, policy.map_bytes // 24))
    entries = [
        Entry(rel, name or Path(rel).stem, description)
        for rel, name, description in rows
    ]
    return compose(
        counts,
        notes.utc_date(newest) if newest else "",
        entries,
        budget=policy.map_bytes,
    )


@dataclass(frozen=True)
class Written:
    changed: bool
    named: int = 0
    kept: Path | None = None
    """Where the file is that stood there. After a failure: where a version is that somebody saved in that moment."""
    was: Standing = "generated"
    """What that file is."""
    failed: str = ""
    """Why the map is not up to date, as an error code. What the command itself did stands."""


@dataclass(frozen=True)
class Restored:
    source: Path
    """The kept file whose text is the index file again."""
    until: str
    """The day on which the map took its place. Notes recorded since are not in it."""
    kept: Path | None
    """Where the map is that stood there, when somebody had added to it."""


def _there(store: stores.Store) -> tuple[folders.File | None, Standing]:
    """The index file as it stands. A link, a folder or a file of no sensible size is never read or replaced."""
    path = store.folder / notes.INDEX_NAME
    with folders.opened(store) as top:
        try:
            most = store.rules.max_note_bytes
            file = folders.read(top, notes.INDEX_NAME, most=most)
        except PermissionError:
            return None, "unreadable"
    if file is None:
        return None, "unreadable" if os.path.lexists(path) else "missing"
    return (file, _kind(file.data)) if file.whole else (None, "unreadable")


def _kind(data: bytes) -> Standing:
    text = data.decode("utf-8", errors="replace")
    if notes.is_generated(text):
        return "generated"
    return "edited" if notes.is_edited(text) else "by_hand"


def standing(store: stores.Store) -> tuple[Standing, int, int]:
    """What the index file is now, its size in bytes and its number of lines."""
    file, kind = _there(store)
    data = file.data if file else b""
    return kind, len(data), data.count(b"\n")


def _said(store: stores.Store, file: Path) -> bytes:
    """What a file in the harness's corner says. A link that somebody put in the place of the index file says nothing:
    it is not followed."""
    with folders.opened(store) as top:
        rel = file.relative_to(store.folder).as_posix()
        found = folders.read(top, rel, most=1 << 30)
    return found.data if found else b""


def _exchange(
    store: stores.Store, data: bytes, was: Standing, mode: int, clock: Clock
) -> tuple[Path, bytes]:
    """Put ``data`` in the place of the index file. Returns where the file is that stood there, and what it said."""
    from harness_core.skills import (
        swap,
    )  # only writers need it, and a question should not pay to load it

    path = store.folder / notes.INDEX_NAME
    stamp = utc_stamp(read_ns(clock=clock)).replace("-", "").replace(":", "")
    name = f"{stamp}-{secrets.token_hex(4)}.txt"

    def corner(kind: Standing) -> Path:
        folder = index.KEPT if kind == "by_hand" else MAPS
        with (
            folders.opened(store) as top,
            folders.corner(top, folder.rsplit("/", 1)[-1]),
        ):
            return store.folder / folder / name

    aside = corner(was)
    files.atomic_write(aside, data, mode=mode, replace=False)
    try:
        swap.exchange_back(aside, path)
    except OSError as exc:
        if exc.errno in _NO_EXCHANGE:
            raise HarnessError("memory_replace_unsupported") from None
        if exc.errno == errno.ENOENT:
            raise HarnessError("memory_map_changed", paths=[path]) from None
        # A failed sync comes after the exchange and does not undo it.
        if _said(store, aside) == data:
            raise HarnessError("memory_map_unwritable", paths=[path]) from None
    came = _said(store, aside)
    if (_kind(came) == "by_hand") != (was == "by_hand"):
        # Somebody put another kind of file there in that moment.
        right = corner(_kind(came))
        os.rename(aside, right)
        aside = right
    return aside, came


def write(
    config: paths.HarnessPaths,
    writer: record.Writer,
    *,
    clock: Clock = SYSTEM,
    only_ours: bool = False,
) -> Written:
    """Make the map from what is in the folder now and put it in place. The caller holds the store's lock (`writer`).

    ``only_ours``: only in the place of a map exactly as it was generated, or of no file. What somebody else saved in
    the same moment gets its place back."""
    store = writer.store
    if not store.rules.generated_map:
        raise HarnessError("memory_map_not_opted_in")
    path = store.folder / notes.INDEX_NAME
    there, was = _there(store)
    if was == "unreadable":
        raise HarnessError("memory_map_unwritable", paths=[path])
    if only_ours and was not in ("generated", "missing"):
        return Written(False, was=was, failed=f"memory_map_{was}")
    retired = writer.record.retired
    with index.Index(config, store, retired=retired, clock=clock) as cache:
        cache.look()
        text, named = build(cache, store.rules)
    data = text.encode()
    if there is None:
        if not files.atomic_write(path, data, mode=_MODE, replace=False):
            raise HarnessError("memory_map_changed", paths=[path])
        return Written(True, named)
    if there.data == data:
        return Written(False, named)
    aside, came = _exchange(store, data, was, there.info.st_mode & 0o777, clock)
    kind = _kind(came)
    if only_ours and kind != "generated":
        # The two change places again. If somebody saved once more, that is what is beside now, and it is named.
        from harness_core.skills import swap

        swap.exchange_back(aside, path)
        kept = aside if _said(store, aside) != data else None
        return Written(False, kept=kept, was=kind, failed="memory_map_changed")
    return Written(True, named, aside, kind)


def follow(
    config: paths.HarnessPaths, writer: record.Writer, *, clock: Clock = SYSTEM
) -> Written | None:
    """Bring the map up to date for a command that has done its own work by now, where the workspace has one: what became
    of the map, or why it could not follow. Such a command does not fail for it. One that did would be made again, and
    `add` would find its own note in the way."""
    store = writer.store
    if not store.rules.generated_map or store.scope != "project":
        return None
    try:
        return write(config, writer, clock=clock, only_ours=True)
    except HarnessError as exc:
        return Written(False, failed=exc.code)
    except sqlite3.Error:
        return Written(False, failed="memory_cache_failed")
    except OSError:
        # A full disk, or a folder that may not be written in.
        return Written(False, failed="memory_map_unwritable")


def restore(store: stores.Store, *, clock: Clock = SYSTEM) -> Restored:
    """Put the text of the latest index kept by hand back in place of the map. The caller holds the store's lock. Refused
    when the file there now is kept by hand itself: it is the newer one."""
    path = store.folder / notes.INDEX_NAME
    latest: tuple[str, bytes] | None = None
    with folders.opened(store) as top, folders.below(top, index.KEPT) as kept:
        names = sorted(os.listdir(kept), reverse=True) if kept is not None else []
        for name in names:
            file = folders.read(top, f"{index.KEPT}/{name}", most=1 << 30)
            # A command that was stopped before the exchange leaves its map here.
            if file is not None and _kind(file.data) == "by_hand":
                latest = name, file.data
                break
    if latest is None:
        raise HarnessError("memory_map_no_history")
    name, data = latest
    source, until = store.folder / index.KEPT / name, day(name)
    there, was = _there(store)
    if was == "unreadable":
        raise HarnessError("memory_map_unwritable", paths=[path])
    if there is None:
        if not files.atomic_write(path, data, mode=_MODE, replace=False):
            raise HarnessError("memory_map_changed", paths=[path])
        return Restored(source, until, None)
    if there.data == data:
        return Restored(source, until, None)
    if was == "by_hand":
        raise HarnessError("memory_map_not_generated", paths=[path])
    aside, came = _exchange(store, data, was, there.info.st_mode & 0o777, clock)
    return Restored(source, until, aside if _kind(came) != "generated" else None)


def day(name: str) -> str:
    """The day in the name of a kept file."""
    return f"{name[:4]}-{name[4:6]}-{name[6:8]}"
