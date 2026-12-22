"""Retire notes that are no longer current, reversibly, and bring a run back.

Mechanical: no model reads a note, and nothing is deleted. A note that matches a move rule and no keep rule
is moved into an archive run; the lines that pointed at it in the index file and in list notes are dropped or
reworded; every move and every edited file is recorded first, so `undo` restores a run byte for byte.

What moves (one rule, and no keep rule):

- ``status``: the note's type is ``project`` (work status) and its file was last written more than N days
  before the newest note in the same folder. Age is measured against the project's own last activity, so a
  project that has simply been idle keeps its latest state. Age is the file's time, not the ``modified``
  field: where the two differ the file's time is the later one, and the later one retires less.
- ``labelled``: its name, description or first heading starts with SUPERSEDED, OBSOLETE, RETIRED, ARCHIVED or
  DEPRECATED.

What stays: the index file; a list note (ten or more links); a ``status`` note whose name or description
carries a standing-rule word; every other type unless labelled; a file with a credential-looking name (never
opened, never moved); a note that changed while the run was looking at it; and a note that a live ordinary
note links to, because a link to a note that is gone reads as "not written yet" and invites writing it again.
Such a note can go in a later run, once the notes that link to it have gone.
"""

import contextlib
import os
import re
import stat
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

from harness_core import files, paths
from harness_core.errors import HarnessError
from harness_core.memory import archive, index, links, notes, stores

LABEL: Final = re.compile(r"^\W*(SUPERSEDED|OBSOLETE|RETIRED|ARCHIVED|DEPRECATED)\b")
STANDING: Final = re.compile(
    r"\b(owner|ruling|rule|rules|never|always|must|policy|decision|constraint|standing|do not|don't)\b",
    re.I,
)
_DAY_NS: Final = 86_400 * 1_000_000_000


@dataclass(frozen=True)
class Row:
    """What the search cache knows of one live note: all a plan needs, with no note opened again."""

    id: int
    rel: str
    type: str
    name: str
    description: str
    heading: str
    mtime_ns: int
    size: int
    links: int

    @property
    def keys(self) -> set[str]:
        """Every way a link can name this note: its file name, the name it gives itself, its file's stem."""
        file = self.rel.rsplit("/", 1)[-1]
        return {key for key in (file, self.name, file.removesuffix(".md")) if key}


@dataclass(frozen=True)
class Move:
    rel: str
    rule: str
    size: int
    mtime_ns: int
    name: str


@dataclass(frozen=True)
class Plan:
    notes: int
    moves: tuple[Move, ...]
    kept: dict[str, int]
    """Notes a move rule matched and a keep rule held back, by rule: ``standing_words``, ``linked``, ``list``."""
    lists: tuple[str, ...]
    """The list notes (ten or more links): with the index, the only files whose lines a run edits."""
    names: dict[str, frozenset[str]]
    """For every live note, by its path: the names a ``[[link]]`` can call it by."""


def choose(rows: Sequence[Row], edges: Iterable[tuple[int, str]], *, days: int) -> Plan:
    """What a run would move. ``edges`` are (linking note, link target) pairs as the cache keeps them."""
    newest = max((row.mtime_ns for row in rows), default=0)
    lists = {row.id for row in rows if row.links >= notes.HUB_LINKS}
    kept = {"standing_words": 0, "linked": 0, "list": 0}
    chosen: dict[int, str] = {}
    for row in rows:
        labelled = any(
            LABEL.search(text) for text in (row.name, row.description, row.heading)
        )
        old = row.type == "project" and newest - row.mtime_ns > days * _DAY_NS
        if not (labelled or old):
            continue
        if row.id in lists:
            kept["list"] += 1
        elif not labelled and STANDING.search(f"{row.name} {row.description}"):
            kept["standing_words"] += 1
        else:
            chosen[row.id] = "labelled" if labelled else "status"
    # A chosen note that a live ordinary note links to stays. Staying makes it live, so what it links to stays
    # too: one walk over the links, however many notes there are.
    named: dict[str, set[int]] = defaultdict(set)
    for row in rows:
        for key in row.keys:
            named[key].add(row.id)
    linkers: dict[int, set[int]] = defaultdict(set)
    outgoing: dict[int, set[int]] = defaultdict(set)
    for source, target in edges:
        if source in lists:
            continue
        for dest in named.get(target, ()):
            linkers[dest].add(source)
            outgoing[source].add(dest)
    # Asked one linker at a time: a set minus the keys of `chosen` would walk every chosen note, for every note.
    queue = [
        note for note in chosen if any(source not in chosen for source in linkers[note])
    ]
    while queue:
        note = queue.pop()
        if chosen.pop(note, None) is None:
            continue
        kept["linked"] += 1
        queue.extend(dest for dest in outgoing[note] if dest in chosen)
    by_id = {row.id: row for row in rows}
    moves = sorted(
        (
            Move(row.rel, rule, row.size, row.mtime_ns, row.name)
            for row, rule in ((by_id[note], rule) for note, rule in chosen.items())
        ),
        key=lambda move: (move.mtime_ns, move.rel),
    )
    return Plan(
        notes=len(rows),
        moves=tuple(moves),
        kept=kept,
        lists=tuple(sorted(by_id[note].rel for note in lists)),
        names={
            row.rel: frozenset(key for key in row.keys if not key.endswith(".md"))
            for row in rows
        },
    )


def plan(cache: index.Index, *, days: int) -> Plan:
    """What a run would move from the store ``cache`` is over, from what the cache already knows: two
    statements, whatever the number of notes, and no note opened."""
    rows, edges = cache.census()
    return choose([Row(*row) for row in rows], edges, days=days)


@dataclass
class Outcome:
    moved: list[tuple[str, Path]] = field(default_factory=list[tuple[str, Path]])
    skipped: list[tuple[str, str]] = field(default_factory=list[tuple[str, str]])
    """Notes the plan chose that did not move, with why: ``changed`` or ``gone``."""
    edited: links.Edited = field(default_factory=links.Edited)


def apply(
    config: paths.HarnessPaths,
    store: stores.Store,
    plan: Plan,
    run: archive.Run,
    *,
    limit: int,
    edit_index: bool = True,
) -> Outcome:
    """Move what ``plan`` chose out of ``store`` into ``run``, then bring the index and the list notes up to date.
    ``edit_index`` is false where the index file is a generated start map, which is written again instead."""
    if store.linked:
        raise HarnessError("memory_store_linked")
    outcome = Outcome()
    with files.exclusive_lock(stores.state_dir(config, store) / stores.LOCK):
        intents: list[dict[str, Any]] = []
        for move in plan.moves:
            path = store.real / move.rel
            try:
                sha, size, info = archive.digest(path)
            except OSError, HarnessError:
                outcome.skipped.append((move.rel, "gone"))
                continue
            if (info.st_size, info.st_mtime_ns) != (move.size, move.mtime_ns):
                outcome.skipped.append((move.rel, "changed"))
                continue
            intents.append(
                {
                    "op": "move",
                    "from": str(path),
                    "to": str(run.slot(store, move.rel)),
                    "sha256": sha,
                    "size": size,
                    "rule": move.rule,
                }
            )
        run.record_all(intents)  # every intent is on disk before the first note moves
        after: list[dict[str, Any]] = []
        # One rename each: a note moves by itself, so that what is kept is what stood there.
        for row in intents:
            source, kept = Path(row["from"]), Path(row["to"])
            rel = source.relative_to(store.real).as_posix()
            try:
                arrived = run.take(source, kept)
            except FileNotFoundError:
                after.append({"op": "abandoned", "to": str(kept)})
                outcome.skipped.append((rel, "gone"))
                continue
            if arrived == (row["sha256"], row["size"]):
                outcome.moved.append((rel, kept))
            elif archive.put_back(kept, source):
                # Saved by someone between the look and the move: it is current, so it goes back.
                after.append(
                    {
                        "op": "restore",
                        "note": str(source),
                        "archived": str(kept),
                        "sha256": arrived[0],
                        "size": arrived[1],
                        "reason": "changed",
                    }
                )
                outcome.skipped.append((rel, "changed"))
            else:
                # It changed and its name was taken again at once: what was moved is kept as it arrived.
                after.append(
                    {
                        "op": "moved",
                        "to": str(kept),
                        "sha256": arrived[0],
                        "size": arrived[1],
                    }
                )
                outcome.moved.append((rel, kept))
        run.record_all(after)
        if outcome.moved:
            gone = {rel for rel, _ in outcome.moved}
            outcome.edited = links.edit(
                store,
                run,
                [
                    *([notes.INDEX_NAME] if edit_index else []),
                    *(rel for rel in plan.lists if rel not in gone),
                ],
                _archived(store, gone, plan.names),
                limit=limit,
                pointer=True,
            )
    return outcome


def _archived(
    store: stores.Store, gone: set[str], names: dict[str, frozenset[str]]
) -> links.Fate:
    """The fate of a link after the notes at ``gone`` left. A Markdown link is archived when it points at one
    of them and nothing stands at that path now. A ``[[name]]`` is archived when one of them answered to the
    name and no note that stays does."""
    empty: frozenset[str] = frozenset()
    left = set(empty.union(*(names.get(rel, empty) for rel in gone)))
    stay = set(empty.union(*(keys for rel, keys in names.items() if rel not in gone)))

    def fate(kind: str, target: str) -> str | None:
        if kind == "file":
            if target in gone and not os.path.lexists(store.real / target):
                return links.ARCHIVED
        elif target in left and target not in stay:
            return links.ARCHIVED
        return links.STILL_THERE

    return fate


def archive_cache(
    config: paths.HarnessPaths, store: stores.Store, *, max_note_bytes: int
) -> index.Index:
    """The search cache over what was archived out of ``store``, in every run: one cache per store, over the
    archive's own folder, looking only inside ``run-*/<this store>/notes``.

    A store is known in a run by its id. The first run on a machine was made by a one-off script that used the
    name of Claude's project folder instead, so that name counts too for a store that is such a folder."""
    keys = {store.id}
    if store.real.name == "memory" and store.real.parent.parent.name == "projects":
        keys.add(store.real.parent.name)

    def wanted(rel: str, folder: bool) -> bool:
        parts = rel.split("/")
        if len(parts) == 1:
            return folder and parts[0].startswith("run-")
        if parts[1] not in keys:
            return False
        if len(parts) == 2:
            return folder
        return parts[2] == "notes" and (folder or len(parts) > 3)

    state = config.ensure_state_dir(stores.state_dir(config, store) / "archive")
    return index.Index(
        archive.root(config), state, max_note_bytes=max_note_bytes, wanted=wanted
    )


def archived_from(store: stores.Store, rel: str) -> tuple[str, Path]:
    """The run an archived note is in and where it stood, from its path inside the archive."""
    run, _key, _notes, *rest = rel.split("/")
    return run, store.real.joinpath(*rest)


# --- undo -----------------------------------------------------------------------------------------------------


@dataclass
class Undone:
    restored: list[str] = field(default_factory=list[str])
    unedited: list[str] = field(default_factory=list[str])
    set_aside: list[tuple[str, str]] = field(default_factory=list[tuple[str, str]])
    """A note that had taken a restored note's name, and where it is kept now."""
    left: list[tuple[str, str]] = field(default_factory=list[tuple[str, str]])
    """What could not be put back, with why. Nothing here was changed."""
    already: int = 0
    """Steps that needed nothing: put back before, or never carried out."""
    replacements: list[str] = field(default_factory=list[str])
    """Notes that replaced a restored note under another name. They stay where they are."""
    would: dict[str, str] = field(default_factory=dict[str, str], repr=False)
    """Dry run only: the SHA-256 each file would have after the steps looked at so far."""


def _store_of(
    path: Path, known: Sequence[stores.Store]
) -> tuple[stores.Store, str] | None:
    """The store ``path`` belongs to and its path inside it, by the store's folder as written or as resolved."""
    for store in known:
        for base in (store.real, store.folder):
            try:
                return store, path.relative_to(base).as_posix()
            except ValueError:
                continue
    return None


def touches(run: archive.Run, others: Sequence[stores.Store]) -> bool:
    """Whether ``run`` moved or edited anything in one of ``others``."""
    return any(
        _store_of(Path(str(row[key])), others)
        for row in run.rows()
        for key in ("from", "file", "note")
        if key in row
    )


def undo(
    config: paths.HarnessPaths,
    run: archive.Run,
    known: Sequence[stores.Store],
    *,
    limit: int,
    apply: bool,
) -> Undone:
    """Put back what ``run`` moved and edited, newest step first. With ``apply`` false nothing is changed and
    the result says what would be.

    The manifest is checked whole before anything is touched. A step is carried out only when the file it
    touches is exactly what the run left there: a note is returned only to a free name (or exchanged with the
    note that replaced it, when that note is unchanged), and an edited file is returned to its original only if
    nobody has edited it since."""
    rows = run.rows()
    for row in rows:
        for key in ("to", "original", "archived", "kept"):
            if key in row and not run.holds(Path(str(row[key]))):
                raise HarnessError(
                    "memory_manifest_invalid", detail={"reason": "outside_run"}
                )
    abandoned = {str(row["to"]) for row in rows if row["op"] == "abandoned"}
    never_added = {
        str(row["note"]) for row in rows if row["op"] == "abandoned" and "note" in row
    }
    arrived = {
        str(row["to"]): str(row["sha256"]) for row in rows if row["op"] == "moved"
    }
    put_back = {str(row["archived"]) for row in rows if row["op"] == "restore"}
    unedited: dict[tuple[str, str], int] = defaultdict(int)
    for row in rows:
        if row["op"] == "unedit":
            unedited[(str(row["file"]), str(row["written_sha256"]))] += 1
    added = {
        str(row["note"]): row
        for row in rows
        if row["op"] == "add" and str(row["note"]) not in never_added
    }
    result = Undone()
    by_store: dict[str, tuple[stores.Store, list[tuple[dict[str, Any], str]]]] = {}
    for row in reversed(rows):
        if row["op"] not in ("move", "edit"):
            continue
        where = Path(str(row["from" if row["op"] == "move" else "file"]))
        found = _store_of(where, known)
        if found is None or not found[0].present:
            result.left.append((str(where), "store_gone"))
            continue
        store, rel = found
        by_store.setdefault(store.id, (store, []))[1].append((row, rel))
    for store, steps in by_store.values():
        if store.linked:
            result.left.extend(
                (str(store.real / rel), "store_linked") for _, rel in steps
            )
            continue
        # A dry run only looks: it takes no lock and leaves nothing behind, not even a state folder.
        lock = (
            files.exclusive_lock(stores.state_dir(config, store) / stores.LOCK)
            if apply
            else contextlib.nullcontext()
        )
        # What was put back is recorded once for the store, after it: a sync per note would cost more than
        # every move together. A run stopped before that loses nothing, because each step is judged again by
        # what is on disk.
        done: list[dict[str, Any]] = []
        with lock:
            try:
                # One file each: a note or an edited file is put back where it stood.
                for row, rel in steps:
                    path = store.real / rel
                    if row["op"] == "edit":
                        key = (str(row["file"]), str(row["written_sha256"]))
                        if str(row["original"]) in abandoned:
                            result.already += 1
                        elif unedited[key]:
                            unedited[key] -= 1
                            result.already += 1
                        else:
                            _unedit(
                                run,
                                store,
                                rel,
                                path,
                                row,
                                result,
                                done,
                                limit=limit,
                                apply=apply,
                            )
                    elif str(row["to"]) in abandoned or str(row["to"]) in put_back:
                        result.already += 1
                    else:
                        expect = arrived.get(str(row["to"]), str(row["sha256"]))
                        _return(
                            run,
                            store,
                            rel,
                            path,
                            row,
                            expect,
                            added,
                            result,
                            done,
                            apply=apply,
                        )
            finally:
                run.record_all(done)
    back = set(result.restored)
    for note, row in added.items():
        former = _store_of(Path(str(row.get("replaces", ""))), known)
        if former is None or str(former[0].real / former[1]) not in back:
            continue
        if str(row.get("replaces")) != note and os.path.lexists(note):
            result.replacements.append(note)
    return result


def _unedit(
    run: archive.Run,
    store: stores.Store,
    rel: str,
    path: Path,
    row: dict[str, Any],
    result: Undone,
    done: list[dict[str, Any]],
    *,
    limit: int,
    apply: bool,
) -> None:
    original = Path(str(row["original"]))
    try:
        was, size, _ = archive.digest(original)
    except OSError, HarnessError:
        result.left.append((str(path), "original_missing"))
        return
    try:
        now, _, info = archive.digest(path)
    except OSError, HarnessError:
        result.left.append((str(path), "gone"))
        return
    # In a dry run a file edited twice by the run is judged as the earlier step would have left it.
    now = result.would.get(str(path), now)
    if now == was:
        result.already += 1
        return
    if now != row["written_sha256"] or size > limit:
        result.left.append((str(path), "changed" if size <= limit else "too_large"))
        return
    if not apply:
        result.would[str(path)] = was
        result.unedited.append(str(path))
        return
    stamp = row.get("mtime_ns")
    if not isinstance(stamp, int):
        stamp = int(float(row.get("mtime", 0)) * 1_000_000_000)
    is_index = Path(rel).name == notes.INDEX_NAME
    try:
        aside = archive.swap_in(
            path,
            original.read_bytes(),
            expect=str(row["written_sha256"]),
            times_ns=None if is_index or not stamp else (stamp, stamp),
            mode=stat.S_IMODE(info.st_mode),
        )
    except HarnessError as exc:
        if exc.code != "memory_replace_unsupported":
            raise
        result.left.append((str(path), "unsupported"))
        return
    if aside is None:
        result.left.append((str(path), "changed"))
        return
    # What the run had written is kept too: nothing leaves without a copy.
    run.take(aside, run.free_slot(store, rel, "undone"))
    done.append(
        {
            "op": "unedit",
            "file": str(row["file"]),
            "written_sha256": row["written_sha256"],
        }
    )
    result.unedited.append(str(path))


def _return(
    run: archive.Run,
    store: stores.Store,
    rel: str,
    path: Path,
    row: dict[str, Any],
    expect: str,
    added: dict[str, dict[str, Any]],
    result: Undone,
    done: list[dict[str, Any]],
    *,
    apply: bool,
) -> None:
    kept = Path(str(row["to"]))
    source = next(
        (
            place
            for place in (kept, Path(str(row.get("via") or kept)))
            if os.path.lexists(place)
        ),
        None,
    )
    try:
        here = archive.digest(path)[0] if os.path.lexists(path) else ""
    except OSError, HarnessError:
        here = "?"
    if source is None:
        if here == expect:
            result.already += 1
        else:
            result.left.append((str(path), "archived_copy_missing"))
        return
    try:
        sha, size, info = archive.digest(source)
    except OSError, HarnessError:
        result.left.append((str(path), "archived_copy_unreadable"))
        return
    if sha != expect:
        result.left.append((str(path), "archived_copy_changed"))
        return
    if here == expect:
        # An undo that stopped between the two steps of putting it back. The archived copy can stay.
        result.already += 1
        return
    took_its_place = added.get(str(row["from"]))
    if here and not (took_its_place and here == took_its_place["sha256"]):
        result.left.append((str(path), "occupied"))
        return
    if not apply:
        result.restored.append(str(path))
        return
    if here:
        # The note that replaced it under the same name, unchanged since: the two change places, and the
        # newer one is kept in the run.
        try:
            aside = archive.swap_in(
                path,
                source.read_bytes(),
                expect=here,
                times_ns=(info.st_atime_ns, info.st_mtime_ns),
                mode=stat.S_IMODE(info.st_mode),
            )
        except HarnessError as exc:
            if exc.code != "memory_replace_unsupported":
                raise
            result.left.append((str(path), "unsupported"))
            return
        if aside is None:
            result.left.append((str(path), "occupied"))
            return
        aside_kept = run.free_slot(store, rel, "undone")
        run.take(aside, aside_kept)
        archive.drop(source, info)  # its bytes now stand at the note's name
        done.append({"op": "set_aside", "note": str(path), "kept": str(aside_kept)})
        result.set_aside.append((str(path), str(aside_kept)))
    else:
        os.makedirs(path.parent, exist_ok=True)
        if not archive.put_back(source, path):
            result.left.append((str(path), "occupied"))
            return
    done.append(
        {
            "op": "restore",
            "note": str(row["from"]),
            "archived": str(kept),
            "sha256": sha,
            "size": size,
        }
    )
    result.restored.append(str(path))
