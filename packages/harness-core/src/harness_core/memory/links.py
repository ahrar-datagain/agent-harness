"""Bring the links to a note that left its store up to date, each edited file as one recorded, undoable change.

A note leaves when it is retired or replaced. A link to it is then a pointer to nothing, which in an index reads
as a file to open and in a note reads as "not written yet". So the lines that pointed at it are edited here, by
the same step for both cases, and nobody has to tidy an index by hand.
"""

import os
import re
import stat
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

from harness_core.errors import HarnessError
from harness_core.memory import archive, notes, startmap, stores

ASK: Final = "harness memory find --archived"
POINTER: Final = (
    f"- Older notes are archived, not deleted. Ask for them: `{ASK} WORDS`."
)
STILL_THERE: Final = ""
ARCHIVED: Final = None
_MD: Final = re.compile(r"\[([^\]]+)\]\(<?([^)>#\s]+\.md)>?(#[^)]*)?\)")
_WIKI: Final = re.compile(r"\[\[([^\]|#]+)([|#][^\]]*)?\]\]")
_LIST_ITEM: Final = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s")

type Fate = Callable[[str, str], str | None]
"""What became of a link target. Called with ``"file"`` and the path inside the store that a Markdown link
points at, or with ``"name"`` and the name inside a ``[[name]]``. Returns `STILL_THERE`, `ARCHIVED`, or the
path or name that took its place."""


def relink(text: str, where: str, fate: Fate) -> tuple[str, int, int]:
    """``text`` with its links brought up to date, the number of lines dropped and of links rewritten.

    ``where`` is the folder of the file the text is from, inside the store. A list line all of whose links were
    archived is dropped. Any other link to an archived note becomes plain words, ``Title (archived)``. A link to
    a note that was replaced points at the note that replaced it."""

    def resolved(target: str) -> str:
        return os.path.normpath(os.path.join(where, target))

    def markdown(match: re.Match[str]) -> str:
        new = fate("file", resolved(match.group(2)))
        if new == STILL_THERE:
            return match.group(0)
        counts[1] += 1
        if new is None:
            return f"{match.group(1)} (archived)"
        target = os.path.relpath(new, where or ".")
        return f"[{match.group(1)}]({target}{match.group(3) or ''})"

    def wiki(match: re.Match[str]) -> str:
        name = match.group(1).strip()
        new = fate("name", name)
        if new == STILL_THERE:
            return match.group(0)
        counts[1] += 1
        rest = match.group(2) or ""
        if new is None:
            return f"{rest[1:].strip() if rest.startswith('|') else name} (archived)"
        return f"[[{new}{rest}]]"

    counts = [0, 0]
    out: list[str] = []
    for line in text.split("\n"):
        fates = [fate("file", resolved(m.group(2))) for m in _MD.finditer(line)]
        fates += [fate("name", m.group(1).strip()) for m in _WIKI.finditer(line)]
        if fates and _LIST_ITEM.match(line) and all(new is None for new in fates):
            counts[0] += 1
            continue
        if any(new != STILL_THERE for new in fates):
            line = _WIKI.sub(wiki, _MD.sub(markdown, line))
        out.append(line)
    return "\n".join(out), counts[0], counts[1]


@dataclass
class Edited:
    files: list[str] = field(default_factory=list[str])
    lines_dropped: int = 0
    links_rewritten: int = 0
    left: list[tuple[str, str]] = field(default_factory=list[tuple[str, str]])
    """Files whose lines still point at a note that left, with why: ``changed`` (someone saved it while this
    ran), ``unsupported`` (the filesystem cannot make two files change places), ``unreadable``."""


def _read(path: Path, limit: int) -> tuple[bytes, os.stat_result] | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            return None
        return os.read(fd, limit + 1), info
    finally:
        os.close(fd)


def edit(
    store: stores.Store,
    run: archive.Run,
    targets: Sequence[str],
    fate: Fate,
    *,
    limit: int,
    pointer: bool = False,
) -> Edited:
    """Bring the links in ``targets`` (paths inside the store) up to date. The caller holds the store's lock.

    For each file that changes, a row is synced first; then the new text takes the file's name and the file
    that stood there goes into the run as it was at that instant. A file someone else saved between the read
    and that instant is left exactly as they saved it, and reported."""
    done = Edited()
    # One file each, and few of them: the index file, the list notes, the notes that link to what left.
    for rel in dict.fromkeys(targets):
        path = store.folder / rel
        got = _read(path, limit)
        if got is None:
            if os.path.lexists(path):
                done.left.append((rel, "unreadable"))
            continue
        data, info = got
        old = data.decode("utf-8", errors="surrogateescape")
        if rel == notes.INDEX_NAME and startmap.is_generated(old):
            continue  # a generated start map is written again by its own command, never edited line by line
        new, dropped, rewritten = relink(old, os.path.dirname(rel), fate)
        is_index = rel == notes.INDEX_NAME
        said = ASK in new or str(run.folder.parent) in new
        if is_index and pointer and (dropped or rewritten) and not said:
            new = new.rstrip("\n") + "\n" + POINTER + "\n"
        if new == old:
            continue
        written = new.encode("utf-8", errors="surrogateescape")
        original = run.free_slot(store, rel, "edited-originals")
        run.record(
            {
                "op": "edit",
                "file": str(path),
                "original": str(original),
                "written_sha256": archive.sha256(written),
                "mtime": info.st_mtime,
                "mtime_ns": info.st_mtime_ns,
            }
        )
        why = ""
        aside: Path | None = None
        try:
            # A note keeps its time, so that the edit does not make an old note look newly written.
            aside = archive.swap_in(
                path,
                written,
                expect=archive.sha256(data),
                times_ns=None if is_index else (info.st_atime_ns, info.st_mtime_ns),
                mode=stat.S_IMODE(info.st_mode),
            )
            why = "" if aside else "changed"
        except HarnessError as exc:
            if exc.code not in ("memory_replace_unsupported", "memory_note_not_found"):
                raise
            why = (
                "unsupported" if exc.code == "memory_replace_unsupported" else "changed"
            )
        if aside is None:
            run.record({"op": "abandoned", "to": str(original)})
            done.left.append((rel, why))
            continue
        run.take(aside, original)
        done.files.append(rel)
        done.lines_dropped += dropped
        done.links_rewritten += rewritten
    return done
