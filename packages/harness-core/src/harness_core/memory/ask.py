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
OLD_PLACES: Final = 2
MOST_WORDS: Final = 200
_DAY_NS: Final = 86_400 * 1_000_000_000
_COLUMNS: Final = ("name", "description", "heading", "body")
_CLAIM: Final = re.compile(r"sha256:([0-9a-f]{64}) (.+)")


@dataclass(eq=False)
class Seen:
    store: stores.Store
    rel: str
    sha: str
    size: int
    at: int
    whole: bool
    note: notes.Note
    hidden: int
    labelled: bool
    supersedes: str
    run: str = ""
    retired_at: int | None = None
    record: retire.Record = retire.Record()
    names: Seen | None = None
    replaces: Seen | None = None
    replaced_by: list[Seen] = field(default_factory=list["Seen"])
    unmet: str = ""
    outdated_by: list[Seen] = field(default_factory=list["Seen"])
    behind: int = 0

    @property
    def path(self) -> Path:
        return self.store.path / self.rel

    @property
    def current(self) -> bool:
        return not (
            self.run or self.labelled or self.replaced_by or self.retired_at is not None
        )


@dataclass
class Folder:
    store: stores.Store
    notes: list[Seen] = field(default_factory=list[Seen])
    listing: folders.Listing = field(default_factory=folders.Listing)
    steady: bool = True
    unread: int = 0
    withheld: int = 0

    @property
    def unreadable(self) -> int:
        return self.unread + self.listing.unreadable + self.listing.moving

    @property
    def unsearched(self) -> int:
        return sum(not seen.whole for seen in self.notes)

    @property
    def complete(self) -> bool:
        return self.steady and not (self.unreadable or self.unsearched)


def claim(rel: str, sha: str) -> str:
    return f"sha256:{sha} {rel}"


def _settle(folder: Folder) -> None:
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
            for rel in sorted(found.listing.notes):
                try:
                    files[rel] = folders.read(
                        top, rel, most=most, head=notes.HEAD_BYTES
                    )
                except OSError:
                    files[rel] = None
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
    topic: tuple[str, ...] = ()
    path: str = ""
    type: str = ""
    limit: int = 5
    archived: bool = False


@dataclass(frozen=True)
class Hit:
    seen: Seen
    via: Seen | None = None


@dataclass(frozen=True)
class Answer:
    hits: list[Hit]
    old: list[Hit]
    matching: int
    matching_old: int
    past: int


def ask(looked: Sequence[Folder], question: Question) -> Answer:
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
    fit = sorted(known, key=lambda seen: (-seen.at, seen.rel))
    if question.path:
        near = [(_closeness(seen, question.path), seen) for seen in fit]
        fit = [seen for close, seen in sorted(near, key=lambda item: -item[0]) if close]
    if not (question.words or question.topic):
        return fit
    rank = _ranks(known, question)
    fit = [seen for seen in fit if id(seen) in rank]
    return sorted(fit, key=lambda seen: rank[id(seen)])


def _closeness(seen: Seen, path: str) -> int:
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
    parts: list[str] = []
    has: set[str] = set()
    for column in _COLUMNS:
        text = set(notes.tokens(getattr(seen.note, column)))
        asked = {*question.words, *(question.topic if column != "body" else ())}
        if asked & text:
            parts.append(column)
            has |= asked & text
    return parts, [w for w in (*question.words, *question.topic) if w in has]
