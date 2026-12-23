"""Say which notes are no longer current, and take it back.

Mechanical: no model reads a note. No note is moved, changed or deleted, and neither is a line that points at one. A
retired note stays where it is and leaves ordinary answers (`record`). `harness memory find --archived` has it.

What a run retires (one rule, and no keep rule):

- ``status``: the note's type is ``project`` (work status) and its file was last written more than N days before the
  newest current note in the same folder. Age is measured against the project's own last activity, so a project that has
  simply been idle keeps its latest state. Age is the file's time, not the ``modified`` field: where the two differ
  the file's time is the later one, and the later one retires less.
- ``labelled``: its name, description or first heading starts with SUPERSEDED, OBSOLETE, RETIRED, ARCHIVED or DEPRECATED.

What stays: a list note (ten or more links), a ``status`` note whose name or description carries a word of a standing
rule, every other type unless labelled, and a file with a credential-looking name. These are read from the whole note,
also from lines that are never shown.

Whoever names one note (`one`) retires it whatever the rules say.
"""

import os
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

from harness_core.errors import HarnessError
from harness_core.memory import folders, index, notes, record, stores

_DAY_NS: Final = 86_400 * 1_000_000_000


@dataclass(frozen=True)
class Chosen:
    rel: str
    sha: str
    """What the note said when it was chosen. If it says something else later, it is current."""
    why: str
    mtime_ns: int


@dataclass(frozen=True)
class Plan:
    notes: int
    """Current notes."""
    chosen: tuple[Chosen, ...]
    kept: dict[str, int]
    """Notes that a rule matched and a keep rule held back, by rule: ``standing_words``, ``list``."""


def plan(cache: index.Index, *, days: int) -> Plan:
    """What a run would retire from the store ``cache`` is over, from what its last look saw: one statement, whatever the
    number of notes, and no note opened."""
    rows = cache.census()
    newest = max((row[3] for row in rows), default=0)
    kept = {"standing_words": 0, "list": 0}
    chosen: list[Chosen] = []
    for rel, sha, kind, mtime_ns, links, labelled, standing in rows:
        old = kind == "project" and newest - mtime_ns > days * _DAY_NS
        if not (labelled or old):
            continue
        if links >= notes.HUB_LINKS:
            kept["list"] += 1
        elif standing and not labelled:
            kept["standing_words"] += 1
        else:
            chosen.append(
                Chosen(rel, sha, "labelled" if labelled else "status", mtime_ns)
            )
    chosen.sort(key=lambda note: (note.mtime_ns, note.rel))
    return Plan(len(rows), tuple(chosen), kept)


def inside(store: stores.Store, given: str) -> tuple[str, folders.File]:
    """A note named the way `find` prints it (its full path), by a path relative to the store, or by its file name with or
    without ``.md``: its path inside the store, and the file. Refuses anything that is not a plain note there."""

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
    return rel, file


def one(store: stores.Store, given: str) -> Chosen:
    rel, file = inside(store, given)
    return Chosen(rel, file.sha, "named", file.info.st_mtime_ns)


def apply(writer: record.Writer, run: str, chosen: Sequence[Chosen]) -> None:
    """One write for all of them, whatever their number: all of them are retired, or none."""
    writer.add([record.Row("retired", run, c.rel, c.sha, c.why) for c in chosen])


@dataclass
class Undone:
    back: list[str] = field(default_factory=list[str])
    """Notes that are current again."""
    changed: list[str] = field(default_factory=list[str])
    """Saved again or removed since, so the run had no hold on what is there now."""
    left: list[tuple[str, str]] = field(default_factory=list[tuple[str, str]])
    """Notes that a later run retired too, with that run. They stay retired."""
    already: int = 0
    beside: list[str] = field(default_factory=list[str])
    """Notes that had taken over from one that is current again. They stay."""


def undo(
    writer: record.Writer | None, store: stores.Store, known: record.Record, run: str
) -> Undone:
    """Take back what ``run`` retired, as far as its row is still the one that counts. Without ``writer`` it only says
    what would happen."""
    out = Undone()
    rows: list[record.Row] = []
    with folders.opened(store) as top:
        for row in known.rows:
            if row.run != run or row.op != "retired":
                continue
            last = known.ruling.get(row.version)
            if last is not None and last is not row and known.counts(last):
                out.left.append((row.note, last.run))
                continue
            if not known.counts(row):
                out.already += 1
                continue
            rows.append(record.Row("undone", run, row.note, row.sha))
            try:
                file = folders.read(
                    top,
                    row.note,
                    most=store.rules.max_note_bytes,
                    head=notes.HEAD_BYTES,
                )
            except PermissionError:
                file = None
            same = file is not None and file.sha == row.sha
            (out.back if same else out.changed).append(row.note)
            if same and row.by:
                out.beside.append(row.by)
    if writer is not None:
        writer.add(rows)
    return out


@dataclass(frozen=True)
class Run:
    name: str
    at: int
    why: dict[str, int]
    """How many notes it retired, by reason."""
    undone: int


def runs(known: record.Record) -> list[Run]:
    """Every run of one store, in the order in which they were made."""
    out: dict[str, Run] = {}
    for row in known.rows:
        if row.op == "retired":
            run = out.setdefault(row.run, Run(row.run, row.at, {}, 0))
            run.why[row.why] = run.why.get(row.why, 0) + 1
    for row in known.ruling.values():
        if row.op == "undone" and row.run in out:
            run = out[row.run]
            out[row.run] = Run(run.name, run.at, run.why, run.undone + 1)
    return list(out.values())


def pointing(store: stores.Store, rels: Sequence[str]) -> tuple[int, ...]:
    """The lines of the index file that link to one of these notes. Nobody changes them: whoever keeps the file does."""
    with folders.opened(store) as top:
        try:
            most = store.rules.max_note_bytes
            file = folders.read(top, notes.INDEX_NAME, most=most)
        except PermissionError:
            file = None
    if file is None:
        return ()
    wanted = {*rels, *(Path(rel).stem for rel in rels)}
    text = file.data.decode("utf-8", errors="replace")
    return tuple(
        number
        for number, line in enumerate(text.split("\n"), 1)
        if wanted & notes.links_in(line)
    )
