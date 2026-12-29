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
AREA, LIST = "backups", "kept"
BESIDE = ".harness-"

type Why = Literal["move", "take", "repair", "prepared", "unexpected"]


@dataclass(frozen=True)
class Entry:
    path: Path
    place: Path
    object: Identity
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
        return found == self.object and (
            self.proof is None or proof(path, self.object) == self.proof
        )


def area(dest: Destination, *, cross: bool) -> Path:
    if cross:
        return dest.path.parent.parent / (BESIDE + dest.key)
    return dest.private / AREA


def proof(path: Path, obj: Identity) -> str | None:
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
    folder = dest.private / LIST
    files.ensure_private_dir(folder)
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
    text = json.dumps(entry.document(), indent=2, sort_keys=True)
    files.atomic_write(entry.file, (text + "\n").encode())
    return entry


def strike(entry: Entry) -> None:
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
    try:
        with tree.directory(folder, owned=True) as fd:
            return sorted(os.listdir(fd))
    except FileNotFoundError:
        return []


def entries(private: Path, stage: str = "") -> tuple[list[Entry], list[Path]]:
    good: list[Entry] = []
    damaged: list[Path] = []
    for name in _listed(private / LIST):
        half_written = name.startswith(".")
        if half_written or not name.startswith(stage):
            continue
        file = private / LIST / name
        try:
            good.append(_parse(file))
        except HarnessError:
            damaged.append(file)
    return good, damaged


def fitting(listed: Iterable[Entry], place: Path) -> Entry | None:
    about = [entry for entry in listed if entry.place == place]
    if not about:
        return None
    found = identify(place)
    return next((entry for entry in reversed(about) if entry.names(place, found)), None)


@dataclass(frozen=True)
class Begun:
    skill: str
    private: Path
    path: Path | None
    place: Path | None
    file: Path | None


@dataclass
class Kept:
    unfinished: list[Begun] = field(default_factory=list[Begun])
    damaged: list[Path] = field(default_factory=list[Path])
    unresolved: list[Path] = field(default_factory=list[Path])
    unread: list[Path] = field(default_factory=list[Path])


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
    result = Kept()
    known: dict[Path, list[Entry]] = {}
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
                if entry is None or entry.why == "unexpected":
                    result.unresolved.append(place)
        except OSError, HarnessError:
            result.unread.append(folder)
    return result
