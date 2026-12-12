"""Internal projection format and durability order. S7 remains the only history."""

import datetime as dt
import hashlib
import os
import stat
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from functools import partial
from itertools import groupby
from pathlib import Path
from typing import Literal

from harness_core import files, journal
from harness_core.errors import HarnessError

from .model import (
    Count,
    Digest,
    Event,
    EventID,
    Fact,
    Family,
    Positive,
    PublicationCodec,
    Stamp,
    VersionRef,
    canonical,
    require,
)

ZERO = "0" * 64


def digest(data: object) -> str:
    return hashlib.sha256(canonical(data).encode()).hexdigest()


def day_name(day: str) -> None:
    require(dt.date.fromisoformat(day).isoformat() == day)


@dataclass(frozen=True)
class Pending(Fact):
    position: Positive
    event_id: EventID
    event_digest: Digest
    target_day: str
    expected_prior_offset: Count

    def validate(self) -> None:
        day_name(self.target_day)


@dataclass(frozen=True)
class Marker(Fact):
    stream: Digest
    generation: EventID
    phase: Literal["preparing", "complete", "gap"] = "complete"
    position: Count = 0
    chain: Digest = ZERO
    event_id: EventID | None = None
    day: str | None = None
    end: Count = 0
    pending: Pending | None = None
    schema: Literal["agent-harness/decision-commit/1"] = (
        "agent-harness/decision-commit/1"
    )

    def validate(self) -> None:
        if self.day is not None:
            day_name(self.day)
        require(
            (self.position > 0)
            == (self.day is not None)
            == (self.event_id is not None)
            == (self.end > 0)
        )
        require((self.phase == "preparing") == (self.pending is not None))
        if self.pending:
            require(self.pending.position == self.position + 1)

    def publish(self, root: Path) -> None:
        files.atomic_write(root / "commit.json", canonical(self.to_dict()).encode())


@dataclass(frozen=True)
class Compare(Fact):
    family: Family
    revision: Count


@dataclass(frozen=True)
class Line(Fact):
    schema: Literal["agent-harness/decision/1"]
    position: Positive
    previous: Digest
    expected_revision: Count
    preconditions: tuple[Compare, ...]
    event: Event

    @property
    def version(self) -> VersionRef:
        return VersionRef(
            self.event.ref,
            self.expected_revision + 1,
            self.event.event_id,
            self.position,
        )


@dataclass(frozen=True)
class Head(Fact):
    version: VersionRef
    prior: VersionRef | None


@dataclass(frozen=True)
class Validity(Fact):
    version: VersionRef
    parents: tuple[VersionRef, ...]
    expires: Stamp | None
    retired: Count = 0


@dataclass(frozen=True)
class Delivery(Fact):
    version: VersionRef
    fingerprint: Digest


@dataclass(frozen=True)
class Binding(Fact):
    key: Digest


def sync(path: Path, *, directory: bool = False, expected: int | None = None) -> None:
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    fd = os.open(path, flags | (os.O_DIRECTORY if directory else 0))
    try:
        info = os.fstat(fd)
        require(
            (stat.S_ISDIR if directory else stat.S_ISREG)(info.st_mode)
            and info.st_uid == os.geteuid(),
            "decision_gap",
        )
        if expected is not None:
            require(info.st_size == expected, "decision_gap")
        files._sync(fd)  # pyright: ignore[reportPrivateUsage]  # U5 also handles macOS full sync.
    finally:
        os.close(fd)


def extent(root: Path, day: str) -> int:
    try:
        info = (root / f"{day}.jsonl").lstat()
    except FileNotFoundError:
        return 0
    require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid(), "decision_gap")
    return info.st_size


def safe_dir(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid(), "decision_gap")
    return True


@dataclass
class Index:
    root: Path
    marker: Marker
    codec: PublicationCodec | None
    changed: set[Path] = field(default_factory=set[Path])
    directories: set[Path] = field(default_factory=set[Path])
    cache: dict[VersionRef, Validity] = field(
        default_factory=dict[VersionRef, Validity]
    )

    def path(self, group: str, key: str) -> Path:
        return self.root / self.marker.generation / group / key[:2] / f"{key}.json"

    def check_dirs(self, path: Path, *, create: bool) -> bool:
        for directory in (path.parents[2], path.parents[1], path.parent):
            if not safe_dir(directory):
                if not create:
                    return False
                files.ensure_private_dir(directory)
                self.directories.add(directory.parent)
        return True

    def put(self, group: str, key: str, item: Fact | journal.Cursor) -> None:
        path = self.path(group, key)
        self.check_dirs(path, create=True)
        data = item.to_dict() if isinstance(item, Fact) else item.to_json()
        files.atomic_write(
            path,
            canonical({"data": data, "digest": digest([group, key, data])}).encode(),
            durable=False,
        )
        self.changed.add(path)
        self.directories.add(path.parent)

    def flush(self) -> None:
        # A marker cannot point at a new generation before its data and names are durable.
        # Issue independent file flushes together. Serial fsync on each projection
        # paid a full storage barrier six times. Join each level before its parents.
        def depth(p: Path) -> int:
            return len(p.parts)

        if not self.changed:
            return
        with ThreadPoolExecutor() as pool:
            list(pool.map(sync, self.changed))
            dirs = sorted(self.directories, key=depth, reverse=True)
            for _, level in groupby(dirs, key=depth):
                list(pool.map(partial(sync, directory=True), level))
        self.changed.clear()
        self.directories.clear()

    def data(self, group: str, key: str) -> object:
        path = self.path(group, key)
        if not self.check_dirs(path, create=False):
            return None
        raw = files.read_state(path, default=False)
        if raw is False:
            return None
        if (
            not isinstance(raw, dict)
            or set(raw) != {"data", "digest"}
            or raw["digest"] != digest([group, key, raw["data"]])
        ):
            raise HarnessError("decision_gap")
        return raw["data"]

    def get[T: Fact](self, cls: type[T], group: str, key: str) -> T | None:
        data = self.data(group, key)
        if data is None:
            return None
        return cls.from_dict(data, stamp_codec=self.codec)

    def head(self, family: Family) -> VersionRef | None:
        key = digest(family.to_dict())
        item = self.get(Head, "heads", key)
        if item is None:
            require(self.data("families", key) is None, "decision_gap")
            return None
        require(item.version.ref.family == family, "decision_gap")
        return (
            item.version
            if item.version.position <= self.marker.position
            else item.prior
        )

    def revision(self, v: VersionRef) -> Line:
        item = self.get(Line, "revisions", digest(v.to_dict()))
        if item is None or item.version != v or v.position > self.marker.position:
            raise HarnessError("decision_gap")
        return item

    def validity(self, v: VersionRef) -> Validity:
        if v not in self.cache:
            found = self.get(Validity, "validity", digest(v.to_dict()))
            if found is None or found.version != v:
                raise HarnessError("missing_validity_entry")
            self.cache[v] = found
        return self.cache[v]

    def invalid(self, roots: tuple[VersionRef, ...], now: str) -> str | None:
        stack = list(roots)
        seen: set[VersionRef] = set()
        while stack:
            v = stack.pop()
            if v in seen:
                continue
            seen.add(v)
            item = self.validity(v)
            require(
                v.position <= self.marker.position
                and all(p.position < v.position for p in item.parents),
                "decision_gap",
            )
            if item.retired and item.retired <= self.marker.position:
                return "stale_dependency"
            if item.expires and item.expires <= now:
                return "expired"
            stack.extend(item.parents)
        return None

    def offset(self, day: str) -> int:
        if day == self.marker.day:
            return self.marker.end
        data = self.data("days", digest(day))
        if data is None:
            return 0
        return journal.Cursor.from_json(data).offset(day)

    def advance(self, line: Line, day: str, end: int) -> None:
        old = self.marker
        if old.day and old.day != day:
            self.put("days", digest(old.day), journal.Cursor(((old.day, old.end),)))
        self.marker = Marker(
            old.stream,
            old.generation,
            "complete",
            line.position,
            digest(line.to_dict()),
            line.event.event_id,
            day,
            end,
        )
        self.cache.clear()
