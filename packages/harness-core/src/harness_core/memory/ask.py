"""One look at the folders of notes, and what a question gets from it.

Nothing is kept between two questions. Each one reads the notes of its workspace, so an answer can never be about what they
said earlier, and there is no store to repair.

The order is what makes an answer safe. First every note is read as one moment shows the folder (`look`). Then what may not
be shown is taken out of each of them, before anything is counted: a hidden word that changed how rare a word is would tell
itself by the order of the answers. Then `_settle` works out, over all notes and whatever the question is, which of them
still hold. Only then does anybody ask something (`ask`).

`find`, `add --replaces`, `retire` and `status` all use this one result.
"""

import contextlib
import os
import re
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

from harness_core import paths
from harness_core.errors import HarnessError
from harness_core.memory import folders, notes, retire, sharing, stores

TRIES: Final = 3
"""How often a folder is looked at again when somebody saved something in the meantime."""
OLD_PLACES: Final = 2
"""Places for old notes after the current ones, and more where the current ones leave some free. Nearly every note has some
word of a question, so without places of their own nobody would ever see an old one."""
MOST_WORDS: Final = 200
"""Distinct words of one question. What SQLite needs for them grows with the square of their number."""
_DAY_NS: Final = 86_400 * 1_000_000_000
_COLUMNS: Final = ("name", "description", "heading", "body")
_CLAIM: Final = re.compile(r"sha256:([0-9a-f]{64}) (.+)")


@dataclass(eq=False)
class Seen:
    """One note as it is now, without what may not be shown, and what the folder as a whole says about it."""

    store: stores.Store
    rel: str
    sha: str
    size: int
    at: int
    """When its file was last written, in nanoseconds."""
    whole: bool
    """Its text was read. One over the size limit is known by its name, description and heading only."""
    note: notes.Note
    hidden: int
    labelled: bool
    supersedes: str
    run: str = ""
    """The run that moved it into the old archive. Such a note no longer holds."""
    retired_at: int | None = None
    record: retire.Record = retire.Record()
    """Who has retired it, and why."""
    names: Seen | None = None
    """The note that it says it takes over from, if that is there as it was then."""
    replaces: Seen | None = None
    """The same, as long as nobody has retired the one that says so."""
    replaced_by: list[Seen] = field(default_factory=list["Seen"])
    """The notes that took over from it. More than one stand side by side."""
    unmet: str = ""
    """The note it says it takes over from, when that is not there any more as it was then."""
    outdated_by: list[Seen] = field(default_factory=list["Seen"])
    """Notes that say they took over from this one, but from what it said at another time."""
    behind: int = 0
    """How many days it is behind the newest note, for a status note that is old."""

    @property
    def path(self) -> Path:
        return self.store.path / self.rel

    @property
    def current(self) -> bool:
        """Nobody said that it no longer holds. Age alone never says so."""
        return not (
            self.run or self.labelled or self.replaced_by or self.retired_at is not None
        )


@dataclass
class Folder:
    """What one look at one folder saw."""

    store: stores.Store
    notes: list[Seen] = field(default_factory=list[Seen])
    listing: folders.Listing = field(default_factory=folders.Listing)
    steady: bool = True
    """Everything in ``notes`` was there at one and the same moment."""
    unread: int = 0
    """Notes that this user may not open, or that kept changing."""
    withheld: int = 0
    """Machine-wide notes that do not pass the leak scan with the private list now. Of a copy: that are not as they came."""

    @property
    def unreadable(self) -> int:
        return self.unread + self.listing.unreadable + self.listing.moving

    @property
    def unsearched(self) -> int:
        """Notes whose text is over the size limit."""
        return sum(not seen.whole for seen in self.notes)

    @property
    def complete(self) -> bool:
        """Every note was read, and all of it."""
        return self.steady and not (self.unreadable or self.unsearched)


def claim(rel: str, sha: str) -> str:
    """How a note says, in its own frontmatter, which note it takes over from: that one's path and everything it says. The
    digest comes first. After a name such as ``login.md`` it would look like that login's password."""
    return f"sha256:{sha} {rel}"


def _settle(folder: Folder) -> None:
    """Work out which notes still hold."""
    known = {seen.rel: seen for seen in folder.notes}
    for seen in folder.notes:
        seen.retired_at = folder.listing.marks.get(retire.mark(seen.rel, seen.sha))
        seen.names = seen.replaces = None
        seen.unmet, seen.behind = "", 0
        seen.replaced_by, seen.outdated_by = [], []
    for seen in folder.notes:
        if not seen.supersedes:
            continue
        said = _CLAIM.fullmatch(seen.supersedes)
        sha, rel = said.groups() if said else ("", seen.supersedes)
        old = known.get(rel)
        if old is not None and old is not seen and old.sha == sha:
            seen.names = old
        # Whoever retires the new note by name takes back what it said. One that was itself replaced still counts: the
        # newest of the three holds, not the oldest.
        if seen.retired_at is not None:
            continue
        if seen.names:
            seen.replaces = seen.names
            seen.names.replaced_by.append(seen)
            continue
        seen.unmet = rel
        if old is not None and old is not seen:
            old.outdated_by.append(seen)
    if folder.store.scope != "project":
        return
    newest = max((seen.at for seen in folder.notes if seen.current), default=0)
    for seen in folder.notes:
        behind = (newest - seen.at) // _DAY_NS
        if (
            seen.current
            and seen.note.type == "project"
            and behind > folder.store.rules.old_after_days
        ):
            seen.behind = behind


def look(
    config: paths.HarnessPaths,
    store: stores.Store,
    *,
    screen: sharing.Screen | sharing.Vouched | None = None,
    run: str = "",
) -> Folder:
    """Read every note of a store, as one moment shows it.

    The folder is listed, the notes are read, and the folder is listed again. If the two lists are the same, everything in
    them was there at the moment between. If not, all of it is done once more. After `TRIES` rounds the answer says that the
    notes were changing."""
    if not store.present:
        return Folder(store)
    most, found = store.rules.max_note_bytes, Folder(store, steady=False)
    files: dict[str, folders.File | None] = {}
    records: dict[str, retire.Record] = {}
    screen = screen or sharing.screen(config, store)
    with folders.opened(store) as top:
        for _ in range(TRIES):
            files.clear()
            found.listing = folders.listing(top)
            # By name, so that the same notes are always told in the same order. A folder is listed in any order.
            for rel in sorted(found.listing.notes):
                try:
                    files[rel] = folders.read(
                        top, rel, most=most, head=notes.HEAD_BYTES
                    )
                except OSError:
                    files[rel] = None  # it is there, and this user cannot read it
            marks = {
                rel: retire.mark(rel, file.sha) for rel, file in files.items() if file
            }
            records = {
                rel: retire.read(top, name)
                for rel, name in marks.items()
                if name in found.listing.marks
            }
            found.steady = found.listing == folders.listing(top)
            if found.steady:
                break
    for rel, file in files.items():
        if file is None:
            found.unread += 1
            continue
        text = file.data.decode("utf-8", errors="replace")
        read = notes.read(text, file=rel.rsplit("/", 1)[-1])
        if store.scope == "machine" and not (
            file.whole and screen.passes(rel, file.data, read.note)
        ):
            found.withheld += 1
            continue
        note = read.note
        if not file.whole:
            note = notes.Note(note.name, note.description, note.type, note.heading, "")
        record = records.get(rel, retire.Record())
        if store.scope == "machine" and record.why and not screen.says(record.why):
            record = record._replace(why="")
        found.notes.append(
            Seen(
                store,
                rel,
                file.sha,
                file.info.st_size,
                file.info.st_mtime_ns,
                file.whole,
                note,
                read.hidden,
                read.labelled,
                read.supersedes,
                run,
                record=record,
            )
        )
    _settle(found)
    return found


def heads(seen: Seen) -> list[Seen]:
    """The current notes that took over from this one, along the whole chain. Itself, if it is current."""
    found: list[Seen] = []
    pending, met = [seen], set[int]()
    while pending:
        one = pending.pop(0)
        if id(one) in met:
            continue
        met.add(id(one))
        if one.current:
            found.append(one)
        else:
            pending += one.replaced_by
    return found


@dataclass(frozen=True)
class Question:
    words: tuple[str, ...] = ()
    """`notes.tokens`: looked for everywhere in a note."""
    topic: tuple[str, ...] = ()
    """The same, but only in names, descriptions and headings."""
    path: str = ""
    """A file that the note names."""
    type: str = ""
    limit: int = 5
    archived: bool = False
    """Among the notes that no longer hold, instead of the others."""


@dataclass(frozen=True)
class Hit:
    seen: Seen
    via: Seen | None = None
    """The note that has the words, when this one only took over from it."""


@dataclass(frozen=True)
class Answer:
    hits: list[Hit]
    old: list[Hit]
    matching: int
    """Current notes that match, the given ones too."""
    matching_old: int
    past: int
    """Notes that match and no longer hold. With ``archived`` it is the other way round."""


def ask(looked: Sequence[Folder], question: Question) -> Answer:
    """The notes that fit best, over all these folders together."""
    known = [seen for folder in looked for seen in folder.notes]
    order = _order(known, question)
    matched = {id(seen) for seen in order}
    current: dict[int, Hit] = {}
    old: dict[int, Hit] = {}
    other = 0

    def wanted(seen: Seen) -> bool:
        return not question.type or seen.note.type == question.type

    for seen in order:
        if wanted(seen) and seen.current is question.archived:
            other += 1
        if question.archived:
            if wanted(seen) and not seen.current:
                current[id(seen)] = Hit(seen)
            continue
        # The type asked for is the one of the note that is given, not of the one that has the words.
        for head in filter(wanted, heads(seen)):
            place = old if head.behind else current
            via = None if id(head) in matched else seen
            place.setdefault(id(head), Hit(head, via))
    return Answer(
        list(current.values())[: question.limit],
        list(old.values())[: max(OLD_PLACES, question.limit - len(current))],
        len(current),
        len(old),
        other,
    )


def _order(known: Sequence[Seen], question: Question) -> list[Seen]:
    """Every note that fits the question at all, best first."""
    fit = sorted(known, key=lambda seen: (-seen.at, seen.rel))
    if question.path:
        near = [(_closeness(seen, question.path), seen) for seen in fit]
        fit = [seen for close, seen in sorted(near, key=lambda item: -item[0]) if close]
    if not (question.words or question.topic):
        return fit
    rank = _ranks(known, question)
    fit = [seen for seen in fit if id(seen) in rank]
    # Sorting keeps the order of equals: the newest first.
    return sorted(fit, key=lambda seen: rank[id(seen)])


def _closeness(seen: Seen, path: str) -> int:
    """How surely a note names this file. 0: it does not."""
    wanted = os.path.normpath(path)
    base = os.path.basename(wanted)
    if base not in seen.note.body:
        return 0
    best = 0
    for cited in notes.cites(seen.note.body)[0]:
        if cited == wanted:
            return 3
        if os.path.basename(cited) == base:
            tail = f"/{wanted}".endswith(f"/{cited}") or f"/{cited}".endswith(
                f"/{wanted}"
            )
            best = max(best, 2 if tail else 1)
    return best


def _ranks(known: Sequence[Seen], question: Question) -> dict[int, float]:
    """SQLite's own ranking over every word of the question, on a table in memory that lives as long as this call."""
    plain = " OR ".join(f'"{word}"' for word in question.words)
    about = " OR ".join(f'"{word}"' for word in question.topic)
    match = " OR ".join(
        part
        for part in (plain, about and f"{{name description heading}} : ({about})")
        if part
    )
    with contextlib.closing(sqlite3.connect(":memory:")) as db:
        try:
            db.execute(
                "CREATE VIRTUAL TABLE fts USING "
                f"fts5({', '.join(_COLUMNS)}, tokenize='unicode61 remove_diacritics 2')"
            )
        except sqlite3.OperationalError:
            raise HarnessError(
                "memory_search_unsupported", detail={"sqlite": sqlite3.sqlite_version}
            ) from None
        db.executemany(
            "INSERT INTO fts(rowid, name, description, heading, body) VALUES (?, ?, ?, ?, ?)",
            (
                (
                    n,
                    s.note.name,
                    s.note.description,
                    s.note.heading,
                    s.note.body,
                )
                for n, s in enumerate(known)
            ),
        )
        rows: list[tuple[int, float]] = db.execute(
            "SELECT rowid, bm25(fts, 8.0, 4.0, 2.0, 1.0) FROM fts WHERE fts MATCH ?",
            (match,),
        ).fetchall()
    return {id(known[n]): rank for n, rank in rows}


def where(seen: Seen, question: Question) -> tuple[list[str], list[str]]:
    """In which parts of a note the words of a question stand, and which of them it has."""
    parts: list[str] = []
    has: set[str] = set()
    for column in _COLUMNS:
        text = set(notes.tokens(getattr(seen.note, column)))
        asked = {*question.words, *(question.topic if column != "body" else ())}
        if asked & text:
            parts.append(column)
            has |= asked & text
    return parts, [w for w in (*question.words, *question.topic) if w in has]
