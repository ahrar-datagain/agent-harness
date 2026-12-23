"""What was taken out of an agent's folder and is kept, and the list that says where each thing lies.

An exchange puts one object into a place and what stood there into the place
the first one came from. The list has one small file for each object that is put
aside. It is written before the exchange, so a stop never loses the way to it.
An entry counts only while the object at its place is the one it names. One
that is damaged is named and stops nothing but its own use.

Nobody but a person removes a kept object. An entry is taken back only if its
exchange was never made, so the list grows with every release. The place is
asked as well as the list: what lies there and is named by no entry that fits is
unresolved, and every command that shows what is kept says so.
"""

import itertools
import json
import os
from collections.abc import Collection, Iterable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal, cast, get_args

from harness_core import clock, files, fs
from harness_core.errors import HarnessError

from . import ownership, tree
from .manifest import DIGEST
from .ownership import Destination, Identity, Pending, Receipt, identify

SCHEMA = "agent-harness/skill-kept/1"
# Below a placement's own folder of records: what is kept, and the list of it.
AREA, LIST = "backups", "kept"
# On the agent's own volume, where the records are on another one.
BESIDE = ".harness-"

# move, take, repair   what put the release's skill in its place
# prepared             a command stopped before it had placed this. No agent read it
# unexpected           it came into the place in the moment before an exchange
type Why = Literal["move", "take", "repair", "prepared", "unexpected"]


@dataclass(frozen=True)
class Entry:
    # Where it stood in the agent's folder, and where it is kept.
    path: Path
    place: Path
    object: Identity
    # What tells it from an equal object made later. None: the volume gives no such proof.
    proof: str | None
    why: Why
    at: str
    file: Path

    def document(self) -> dict[str, files.JSON]:
        return {
            "schema": SCHEMA,
            "path": str(self.path),
            "place": str(self.place),
            "object": asdict(self.object),
            "proof": self.proof,
            "why": self.why,
            "at": self.at,
        }

    def names(self, path: Path, found: Identity | None) -> bool:
        """True if what was found at ``path`` is the very object this entry is about."""
        return found == self.object and (
            self.proof is None or proof(path, self.object) == self.proof
        )


def area(dest: Destination, *, cross: bool) -> Path:
    """Where the objects of one placement are kept: always on its own volume, so each stays the same object."""
    if cross:
        return dest.path.parent.parent / (BESIDE + dest.key)
    return dest.private / AREA


def proof(path: Path, obj: Identity) -> str | None:
    """What only this object has, where its volume was seen to give every new one another."""
    if obj.mode == "copy":
        return obj.copy_id
    return ownership.copy_generation(path) if obj.mode == "link" else None


def add(
    dest: Destination,
    place: Path,
    at: Path,
    obj: Identity,
    why: Why,
    timer: clock.Clock,
) -> Entry:
    """Say that ``obj``, which is at ``at`` now, is kept in ``place``. ``place`` is on the volume that is asked for a proof."""
    folder = dest.private / LIST
    files.ensure_private_dir(folder)
    # Named after the place, so whoever ends a run reads what is about it and nothing else.
    names = (folder / f"{place.name}-{number}.json" for number in itertools.count())
    file = next(name for name in names if not os.path.lexists(name))
    sync(dest.private)
    sure = obj.mode != "other" and ownership.stable_identity(place.parent, obj.mode)
    entry = Entry(
        dest.path,
        place,
        obj,
        proof(at, obj) if sure else None,
        why,
        clock.utc_stamp(clock.read_ns(clock=timer)),
        file,
    )
    # Every sign of a path and of a link's text is written, also one that is no text.
    text = json.dumps(entry.document(), indent=2, sort_keys=True)
    files.atomic_write(entry.file, (text + "\n").encode())
    return entry


def strike(entry: Entry) -> None:
    """Take back an entry whose exchange was never made."""
    with tree.directory(entry.file.parent, owned=True) as fd:
        folder = fs.SafeDir(entry.file.parent, fd)
        info = folder.info(entry.file.name)
        if info is not None:
            folder.remove_file(entry.file.name, info)
            os.fsync(fd)


def sync(path: Path) -> None:
    with tree.directory(path) as fd:
        os.fsync(fd)


def _parse(file: Path) -> Entry:
    """An entry, as long as it is about the placement in whose folder of records it lies."""
    private = file.parent.parent
    try:
        data = cast(dict[str, Any], files.read_state(file))
        entry = Entry(
            Path(data["path"]),
            Path(data["place"]),
            Identity(**data["object"]),
            data["proof"],
            data["why"],
            data["at"],
            file,
        )
        clock.parse_utc_stamp(entry.at)
        if (
            entry.why not in get_args(Why.__value__)
            or ownership.key(entry.path) != private.name
            or entry.place.parent
            not in (
                private / AREA,
                entry.path.parent.parent / (BESIDE + private.name),
            )
            or entry.document() != data
        ):
            raise ValueError
    except OSError, ValueError, KeyError, TypeError, RecursionError, HarnessError:
        raise HarnessError("skill_kept_invalid") from None
    return entry


def _listed(folder: Path) -> list[str]:
    """The names in a folder that nobody else can write in. A folder that is not there holds none."""
    try:
        with tree.directory(folder, owned=True) as fd:
            return sorted(os.listdir(fd))
    except FileNotFoundError:
        return []


def entries(private: Path, stage: str = "") -> tuple[list[Entry], list[Path]]:
    """The list of one placement, or what it says about one stage, oldest first, and the files in it that are no entry."""
    good: list[Entry] = []
    damaged: list[Path] = []
    for name in _listed(private / LIST):
        # One with a dot is what a stopped write left beside the file it was for.
        if name.startswith(".") or not name.startswith(stage):
            continue
        file = private / LIST / name
        try:
            good.append(_parse(file))
        except HarnessError:
            damaged.append(file)
    return good, damaged


def fitting(listed: Iterable[Entry], place: Path) -> Entry | None:
    """The newest entry that names what lies in ``place`` now."""
    about = [entry for entry in listed if entry.place == place]
    if not about:
        return None
    found = identify(place)
    return next((entry for entry in reversed(about) if entry.names(place, found)), None)


@dataclass(frozen=True)
class Begun:
    """An interrupted installation, by its record. Nothing in its place is anybody's to put back before it is ended."""

    skill: str
    # The folder of its record, in the folder of all records it is one of.
    private: Path
    # Where the skill was to stand. None: no entry says it, and it is in none of the homes that were asked about.
    path: Path | None
    # What it has prepared or taken out, as long as that is there.
    place: Path | None
    # An entry of the list, which has the path in full.
    file: Path | None


@dataclass
class Kept:
    """All that is kept, asked of the list and of the places themselves."""

    # What an entry names and what is really there.
    entries: list[Entry] = field(default_factory=list[Entry])
    # Installations that no run has ended yet.
    unfinished: list[Begun] = field(default_factory=list[Begun])
    # Files of the list that cannot be read as an entry.
    damaged: list[Path] = field(default_factory=list[Path])
    # What lies in a place for kept objects and is named by no entry that fits,
    # or came there though nobody had meant to put it aside.
    unresolved: list[Path] = field(default_factory=list[Path])
    # Folders that could not be looked into, so that nobody can say what they hold.
    unread: list[Path] = field(default_factory=list[Path])

    @property
    def clear(self) -> bool:
        return not (self.damaged or self.unresolved or self.unread)


def _begun(
    private: Path,
    record: Receipt,
    plan: Pending,
    listed: list[Entry],
    homes: Collection[Path],
) -> Begun:
    last = listed[-1] if listed else None
    wanted = (home / record.skill for home in homes)
    path = (
        last.path
        if last
        else next((at for at in wanted if ownership.key(at) == private.name), None)
    )
    folder = private / AREA
    if plan.cross and path is not None:
        folder = path.parent.parent / (BESIDE + private.name)
    place = folder / plan.stage
    return Begun(
        record.skill,
        private,
        path,
        place if os.path.lexists(place) else None,
        last.file if last else None,
    )


def look(state: Path, homes: Collection[Path], older: Collection[Path] = ()) -> Kept:
    """Everything kept for the recorded placements and beside the agents' folders ``homes``. Reads only.

    ``state`` holds the records this machine's commands write by. What an
    interrupted installation in it still holds is told apart, and a command
    ends it. No command ends one in an ``older`` folder of records, so what
    that holds is like everything else.
    """
    result = Kept()
    known: dict[Path, list[Entry]] = {}
    # Every folder with kept objects and the key of its placement.
    places: dict[Path, str] = {}
    busy: set[tuple[str, str]] = set()
    for records in (state, *older):
        try:
            keys = [key for key in _listed(records) if DIGEST.fullmatch(key)]
            open_ones = ownership.records(records) if records == state else {}
        except OSError, HarnessError:
            result.unread.append(records)
            continue
        for key in keys:
            private = records / key
            places[private / AREA] = key
            good: list[Entry] = []
            try:
                good, damaged = entries(private)
                result.damaged += damaged
            except OSError, HarnessError:
                result.unread.append(private / LIST)
            for entry in good:
                known.setdefault(entry.place, []).append(entry)
            record = open_ones.get(key)
            if record is not None and record.pending is not None:
                busy.add((key, record.pending.stage))
                result.unfinished.append(
                    _begun(private, record, record.pending, good, homes)
                )
    # An agent's folder can be gone by now, and what was beside it still there.
    beside = {place.parent for place in known if place.parent.name.startswith(BESIDE)}
    for parent in {home.parent for home in homes}:
        try:
            beside.update(
                parent / name for name in os.listdir(parent) if name.startswith(BESIDE)
            )
        except FileNotFoundError:
            continue
        except OSError:
            result.unread.append(parent)
    for folder in beside:
        key = folder.name.removeprefix(BESIDE)
        if DIGEST.fullmatch(key):
            places[folder] = key
    for folder, key in sorted(places.items()):
        try:
            for name in _listed(folder):
                place = folder / name
                if name == "quarantine" or (key, name) in busy:
                    continue
                entry = fitting(known.get(place, ()), place)
                if entry is not None:
                    result.entries.append(entry)
                if entry is None or entry.why == "unexpected":
                    result.unresolved.append(place)
        except OSError, HarnessError:
            result.unread.append(folder)
    return result
