"""The start map: a short generated file that tells a session how to ask for notes, in place of a hand-kept index.

Claude Code loads the first lines of ``MEMORY.md`` when a session starts. A hand-kept one has to list every note
to be useful, so it grows until it is cut off, and someone has to keep it. The map says how to ask and record,
how many notes there are, and names as many notes as fit in the workspace's byte budget (`[memory] map_bytes`):
notes about the person first, then the lists that lead to the most notes, then the newest standing notes.

It is written only where the workspace opted in (``generated_map = true``), only when its text differs from what
is there, and never over anything a person or a session wrote without keeping that first. Claude Code tells its
sessions to add a line to ``MEMORY.md``, so a map gets edited too. Both are copied, named by their content, into
``map-history/`` in the store's state folder: an index that was kept by hand as ``<sha256>.md``, an edited map as
``<sha256>.map.md``. ``restore`` puts the latest hand-kept one back, and never an edited map.
"""

import hashlib
import os
import re
import sqlite3
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal

from harness_core import files, paths
from harness_core.clock import SYSTEM, Clock
from harness_core.errors import HarnessError
from harness_core.memory import archive, index, notes, stores
from harness_core.memory.policy import MemoryPolicy

HISTORY: Final = "map-history"
EDITED: Final = ".map.md"
"""How the name of a kept map ends that somebody had edited. A hand-kept index ends in ``.md`` alone."""
MARK: Final = "<!-- harness-memory-map v1 sha256:"
"""How a generated map is known: this, the first sixteen characters of the SHA-256 of everything after the first
line, and `` -->``. A map someone edited no longer matches and is treated as hand-written."""
_MARK_LINE: Final = re.compile(re.escape(MARK) + r"([0-9a-f]{16}) -->")
_ENTRY_CHARS: Final = 110
_KINDS: Final = ("user", "feedback", "project", "reference")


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


def sealed(body: str) -> str:
    """``body`` with the first line that marks it as generated."""
    digest = hashlib.sha256(body.encode()).hexdigest()[:16]
    return f"{MARK}{digest} -->\n{body}"


def is_generated(text: str) -> bool:
    """Whether ``text`` is a map exactly as this module wrote it."""
    first, _, body = text.partition("\n")
    match = _MARK_LINE.fullmatch(first)
    return bool(match) and hashlib.sha256(body.encode()).hexdigest()[
        :16
    ] == match.group(1)


def is_edited(text: str) -> bool:
    """Whether ``text`` began as a map of this module and was changed since: its mark is there, wherever it is now."""
    return not is_generated(text) and any(
        _MARK_LINE.fullmatch(line.rstrip("\r")) for line in text.split("\n")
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
        "This file is generated. Nobody lists notes here by hand, and an edit made here is replaced.",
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
        size = len(sealed("\n".join([*lines, *opening]) + "\n").encode())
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
    text = sealed("\n".join(lines) + "\n")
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
    named: int
    kept: Path | None
    """Where what somebody had written there is kept: a hand-kept index, or a map with lines added to it."""
    edited: bool = False
    """What is kept is such an edited map."""


def _history(config: paths.HarnessPaths, store: stores.Store) -> Path:
    return config.ensure_state_dir(stores.state_dir(config, store) / HISTORY)


def _keep(
    config: paths.HarnessPaths,
    store: stores.Store,
    data: bytes,
    clock: Clock,
    *,
    edited: bool,
) -> Path:
    """Keep what somebody wrote, named by its content. Kept again, it becomes the latest again."""
    name = hashlib.sha256(data).hexdigest() + (EDITED if edited else ".md")
    target = _history(config, store) / name
    files.atomic_write(target, data, replace=False)
    stamp = clock.now_ns()
    os.utime(target, ns=(stamp, stamp))
    return target


def _there(path: Path, limit: int) -> tuple[bytes, int] | None:
    """The index file as it stands and its mode, or ``None`` where there is none. A link is never read or replaced."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError:
        raise HarnessError("memory_map_unwritable", paths=[path]) from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise HarnessError("memory_map_unwritable", paths=[path])
        return index.read_upto(fd, limit + 1), stat.S_IMODE(info.st_mode)
    finally:
        os.close(fd)


type Standing = Literal["generated", "edited", "by_hand", "missing", "unreadable"]


def standing(path: Path, policy: MemoryPolicy) -> tuple[Standing, int, int]:
    """What the index file is now, its size in bytes and its number of lines."""
    try:
        there = _there(path, policy.max_note_bytes)
    except HarnessError:
        return "unreadable", 0, 0
    if there is None:
        return "missing", 0, 0
    data, _ = there
    text = data.decode("utf-8", errors="replace")
    kind: Standing = (
        "generated"
        if is_generated(text)
        else "edited"
        if is_edited(text)
        else "by_hand"
    )
    return kind, len(data), data.count(b"\n")


def write(
    config: paths.HarnessPaths,
    store: stores.Store,
    policy: MemoryPolicy,
    text: str,
    named: int,
    *,
    clock: Clock = SYSTEM,
) -> Written:
    """Put the map at the store's index file. The caller holds the store's lock and has checked the opt-in.

    Nothing is written when the file already holds this text. A file that was not generated is kept first, and
    the map takes its place in one step, so a save someone made in between is kept too, never overwritten."""
    if store.linked:
        raise HarnessError("memory_store_linked")
    path = store.real / notes.INDEX_NAME
    data = text.encode()
    there = _there(path, policy.max_note_bytes)
    if there is None:
        if not files.atomic_write(path, data, mode=0o644, replace=False):
            raise HarnessError("memory_map_changed", paths=[path])
        return Written(True, named, None)
    current, mode = there
    if current == data:
        return Written(False, named, None)
    was = current.decode("utf-8", errors="replace")
    edited = is_edited(was)
    kept = (
        None
        if is_generated(was)
        else _keep(config, store, current, clock, edited=edited)
    )
    aside = archive.swap_in(path, data, expect=archive.sha256(current), mode=mode)
    if aside is None:
        raise HarnessError("memory_map_changed", paths=[path])
    # A generated map, or what somebody wrote, which `kept` now holds byte for byte.
    archive.discard(aside, archive.sha256(current))
    return Written(True, named, kept, edited)


def kept_index(
    config: paths.HarnessPaths, store: stores.Store, policy: MemoryPolicy
) -> index.Index | None:
    """The search cache over the indexes that were kept by hand until a map took their place, or ``None`` where no map
    did. Such an index can say what no note says. It has a cache of its own, so that it never takes a note's place in
    an answer, and the credential rule holds for it as for any note."""
    if not policy.generated_map:
        return None
    folder = stores.state_dir(config, store) / HISTORY
    if not folder.is_dir():
        return None

    def by_hand(rel: str, is_folder: bool) -> bool:
        return not is_folder and rel.endswith(".md") and not rel.endswith(EDITED)

    state = config.ensure_state_dir(stores.state_dir(config, store) / "kept-index")
    return index.Index(
        folder, state, max_note_bytes=policy.max_note_bytes, wanted=by_hand
    )


@dataclass(frozen=True)
class Restored:
    source: Path
    """The kept file whose text is the index file again."""
    until_ns: int
    """When the map took its place. Notes recorded since are not in it."""
    kept: Path | None
    """Where the map that stood there is kept, when somebody had added to it."""


def restore(
    config: paths.HarnessPaths,
    store: stores.Store,
    policy: MemoryPolicy,
    *,
    clock: Clock = SYSTEM,
) -> Restored:
    """Put the latest hand-kept index file back in place of the map. A map that somebody edited is kept first.
    Refused when the file there now is kept by hand itself: it is the newer one."""
    if store.linked:
        raise HarnessError("memory_store_linked")
    history = stores.state_dir(config, store) / HISTORY
    try:
        with os.scandir(history) as listing:
            kept = [
                (entry.stat(follow_symlinks=False).st_mtime_ns, entry.path)
                for entry in listing
                if entry.name.endswith(".md")
                and not entry.name.endswith(EDITED)
                and entry.is_file(follow_symlinks=False)
            ]
    except FileNotFoundError:
        kept = []
    if not kept:
        raise HarnessError("memory_map_no_history")
    until, name = max(kept)
    latest = Path(name)
    data = latest.read_bytes()
    if archive.sha256(data) != latest.stem:
        raise HarnessError("memory_map_history_changed", paths=[latest])
    path = store.real / notes.INDEX_NAME
    with files.exclusive_lock(stores.state_dir(config, store) / stores.LOCK):
        there = _there(path, policy.max_note_bytes)
        if there is None:
            if not files.atomic_write(path, data, mode=0o644, replace=False):
                raise HarnessError("memory_map_changed", paths=[path])
            return Restored(latest, until, None)
        current, mode = there
        if current == data:
            return Restored(latest, until, None)
        was = current.decode("utf-8", errors="replace")
        added_to = None
        if is_edited(was):
            added_to = _keep(config, store, current, clock, edited=True)
        elif not is_generated(was):
            raise HarnessError("memory_map_not_generated", paths=[path])
        aside = archive.swap_in(path, data, expect=archive.sha256(current), mode=mode)
        if aside is None:
            raise HarnessError("memory_map_changed", paths=[path])
        archive.discard(aside, archive.sha256(current))
    return Restored(latest, until, added_to)


def regenerate(
    config: paths.HarnessPaths,
    store: stores.Store,
    policy: MemoryPolicy,
    *,
    clock: Clock = SYSTEM,
    locked: bool = False,
) -> Written | None:
    """Bring the map up to date after a command changed the store's notes. Nothing happens unless the workspace
    opted in. Written under the store's lock: ``locked`` says the caller already holds it."""
    if not policy.generated_map or not store.present or store.linked:
        return None
    state = stores.state_dir(config, store)
    with index.Index(store.real, state, max_note_bytes=policy.max_note_bytes) as cache:
        cache.look()
        text, named = build(cache, policy)
    if locked:
        return write(config, store, policy, text, named, clock=clock)
    with files.exclusive_lock(state / stores.LOCK):
        return write(config, store, policy, text, named, clock=clock)


def follow(
    config: paths.HarnessPaths,
    store: stores.Store,
    policy: MemoryPolicy,
    *,
    clock: Clock = SYSTEM,
    locked: bool = False,
) -> tuple[Written | None, str]:
    """`regenerate` for a command that has done its own work by now: what became of the map, or why it could not
    follow, as an error code. Such a command does not fail for it. One that did would be made again, and `add` would
    find its own note in the way."""
    try:
        return regenerate(config, store, policy, clock=clock, locked=locked), ""
    except HarnessError as exc:
        return None, exc.code
    except sqlite3.Error:
        return None, "memory_cache_failed"
    except OSError:
        # A full disk, or a folder that may not be written in.
        return None, "memory_map_unwritable"
