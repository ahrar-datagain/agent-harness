"""The day files. `2026/12/22/2026-12-22-<id>.txt` holds what one source, a thread or a session, said on one of the
owner's days.

A source that changed is written again. A piece is known by its key: the new one takes the place of the one before, and a
piece that the source has no more stays. So a source that got shorter takes nothing out of the text.

Two views of each day are made from its files (`history_views`). They are removed before any file of that day changes, so
a view that is there is right, wherever a run ended.

Whoever changes something does so inside `alone`, which holds the one lock of the folder.
"""

import re
from collections import Counter, defaultdict
from collections.abc import Callable, Generator, Iterable, Mapping
from contextlib import contextmanager
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path
from typing import Final
from zoneinfo import ZoneInfo

from harness_core import fs
from harness_core.files import atomic_write, ensure_private_dir, exclusive_lock
from harness_core.history_text import (
    Doc,
    Entry,
    Said,
    changed,
    key_of,
    parse,
    render,
)

__all__ = ["LOCK", "UNREAD", "VIEWS", "Damaged", "Days", "folder_of"]

LOCK: Final = ".lock"
VIEWS: Final = ("_day.txt", "_owner.txt")
UNREAD: Final = "not understood"
_NAME: Final = re.compile(r"(\d{4}-\d\d-\d\d)-([0-9a-f]{12})\.txt")
_NOTE: Final = "for reading and searching. Something can be missing here. The source has the last word."
_GONE: Final = "; gone since "


class Damaged(Exception):
    """A file that is not as this module wrote it. It is left alone and named."""


def folder_of(root: Path, day: date) -> Path:
    return root / f"{day:%Y}" / f"{day:%m}" / f"{day:%d}"


def _by_key(entries: Iterable[Entry]) -> dict[str, Entry]:
    """Every piece under a key of its own. Two files of a session can both have a piece. And a program can give an id out
    again: then the second piece with it gets another key, by its place among them."""
    found: dict[str, Entry] = {}
    seen, times = set[tuple[object, ...]](), Counter[str]()
    for e in entries:
        if (what := (e.key, e.at, e.who, e.text)) in seen:
            continue
        seen.add(what)
        times[e.key] += 1
        if times[e.key] > 1:
            e = replace(e, key=key_of(f"{e.key} {times[e.key]}"))
        found[e.key] = e
    return found


class Days:
    def __init__(self, root: Path, zone: ZoneInfo) -> None:
        self.root, self.zone = root, zone
        self.written = 0
        self.damaged: set[Path] = set()
        self._alone = False

    @contextmanager
    def alone(self) -> Generator[None]:
        # A look at whether a run is at work holds the lock for an instant.
        with exclusive_lock(self.root / LOCK, timeout_s=2):
            self._alone = True
            try:
                yield
            finally:
                self._alone = False

    def path(self, day: date, key: str) -> Path:
        return folder_of(self.root, day) / f"{day}-{key}.txt"

    def walk(self) -> dict[str, dict[date, Path]]:
        """The files of every source, by the key in their names. It looks into none of them."""
        found: defaultdict[str, dict[date, Path]] = defaultdict(dict)
        for path in sorted(self.root.glob("[0-9]*/[0-9]*/[0-9]*/*.txt")):
            if m := _NAME.fullmatch(path.name):
                day = date.fromisoformat(m[1])
                if path == self.path(day, m[2]):
                    found[m[2]][day] = path
        return found

    def read(self, path: Path, day: date) -> Doc:
        try:
            return parse(path.read_bytes(), day, self.zone)
        except ValueError:
            self.damaged.add(path)
            raise Damaged from None

    def put(
        self, said: Said, files: Mapping[date, Path], now: datetime
    ) -> dict[date, Path]:
        """Write what a source says now. ``files`` are those it has. One that something else changed stays as it is. Returns
        the files it has then."""
        key, there = key_of(said.name), dict(files)
        new = _by_key(sorted(said.entries, key=lambda e: e.at))
        days: defaultdict[date, list[Entry]] = defaultdict(list)
        before: dict[date, Doc] = {}
        closed: set[date] = set()
        for day, path in files.items():
            try:
                before[day] = self.read(path, day)
            except Damaged:
                closed.add(day)
                continue
            days[day] += [e for e in before[day].entries if e.key not in new]
        for e in new.values():
            days[e.at.date()].append(e)
        # A piece that has another day now stands there before it goes from the one before.
        loses = {
            day
            for day, doc in before.items()
            if any(e.key in new and new[e.key].at.date() != day for e in doc.entries)
        }
        for day, entries in sorted(days.items(), key=lambda x: (x[0] in loses, x[0])):
            if day in closed:
                continue
            if not entries:
                self.forget([there.pop(day)])
                continue
            unread = {UNREAD: str(said.unread)} if said.unread else {}
            about = {"note": _NOTE, **said.about, **unread}
            about |= {"day": f"{day} {self.zone.key}", "read": f"{now:%Y-%m-%d %H:%M}"}
            # In the order of time. The text knows whole seconds: within one, what stood there stays first.
            entries.sort(key=lambda e: int(e.at.timestamp()))
            doc = Doc(said.title, about, entries)
            if old := before.get(day):
                same = {**about, "read": old.about.get("read", "")}
                if render(replace(doc, about=same)) == render(old):
                    continue
            there[day] = self.path(day, key)
            self._write(there[day], day, render(doc))
        return there

    def gone(self, path: Path, day: date, since: date) -> None:
        """Say in a file that its source is no more."""
        try:
            doc = self.read(path, day)
        except Damaged:
            return
        source = doc.about.get("source", "unknown")
        if _GONE not in source:
            doc.about["source"] = f"{source}{_GONE}{since}"
            self._write(path, day, render(doc))

    def clean(self, path: Path, day: date, by: Callable[[str], str]) -> bool:
        """Replace secrets in one file, also in one that something else changed."""
        try:
            data = render(changed(self.read(path, day), by))
        except Damaged:
            text = path.read_bytes().decode("utf-8", "replace")
            data = by(text).encode("utf-8", "replace")
            if data == text.encode("utf-8", "replace"):
                return False
        if data == path.read_bytes():
            return False
        self._write(path, day, data)
        return True

    def _write(self, path: Path, day: date, data: bytes) -> None:
        self._open(day)
        ensure_private_dir(path.parent, base=self.root)
        atomic_write(path, data)
        self.written += 1

    def _open(self, day: date) -> None:
        """Before a file of this day changes, its views go."""
        if not self._alone:
            raise RuntimeError("the folder is not held")
        self._remove(folder_of(self.root, day) / name for name in VIEWS)

    def _remove(self, paths: Iterable[Path]) -> None:
        for path in paths:
            if plan := fs.plan_removal(path, root=self.root):
                plan.apply()

    def forget(self, files: Iterable[Path]) -> None:
        for path in files:
            self._open(date(*map(int, path.parts[-4:-1])))
            self._remove([path])
