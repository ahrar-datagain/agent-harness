"""The day files. `2026/12/22/2026-12-22-<id>.txt` holds what one source, a thread or a session, said on one of the
owner's days.

**A file is only ever added to.** A piece stays in the day where it was first written, also when its source gives it
another time, changes its words or has it no more. Changed words stand beside the earlier ones and say so. So a run can
end between any two files: the next one adds what is missing, and nothing had to go from one file to another. Only what
T3 was still writing gives way to its finished form.

Whoever changes something does so inside `alone`, which holds the one lock of the folder.
"""

import re
from collections import Counter, defaultdict
from collections.abc import Callable, Generator, Iterable, Mapping
from contextlib import contextmanager, suppress
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path
from typing import Final
from zoneinfo import ZoneInfo

from harness_core import fs
from harness_core.credential_text import NOTE
from harness_core.errors import HarnessError
from harness_core.files import atomic_write, ensure_private_dir, exclusive_lock
from harness_core.history_text import (
    STILL_OPEN,
    Doc,
    Entry,
    Said,
    changed,
    key_of,
    parse,
    render,
)

__all__ = [
    "LOCK",
    "NAME",
    "UNREAD",
    "UNREADABLE",
    "Damaged",
    "Days",
    "bytes_of",
    "day_of",
    "folder_of",
    "same",
]

LOCK: Final = ".lock"
UNREAD: Final = "not understood"
# A folder or a file of the text cannot be opened. What it holds could be neither cleaned nor found, so everything stops.
UNREADABLE: Final = "history_text_unreadable"
NAME: Final = re.compile(r"(\d{4}-\d\d-\d\d)-([0-9a-f]{12})\.txt")
_NOTE: Final = "for reading and searching. Something can be missing here. The source has the last word."
_GONE: Final = "; gone since "
_CHANGED: Final = "an earlier piece with this id has other words"


class Damaged(Exception):
    """A file that is not as this module wrote it. It is left alone and named."""


def folder_of(root: Path, day: date) -> Path:
    return root / f"{day:%Y}" / f"{day:%m}" / f"{day:%d}"


def day_of(path: Path) -> date:
    """The day of a file, from its name."""
    return date.fromisoformat(path.name[:10])


def same(e: Entry) -> tuple[str, str, str]:
    """What makes two pieces the same: the id, who said it, and the words. Blanks do not count, nor which kind of secret
    was replaced."""
    return e.key, e.who, " ".join(NOTE.sub("[]", e.text).split())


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

    def folders(self) -> list[Path]:
        """The folder of every day."""
        found = [self.root] if self.root.is_dir() else []
        for digits in (4, 2, 2):
            found = [
                p
                for folder in found
                for p in _inside(folder)
                if p.name.isdecimal() and len(p.name) == digits
            ]
        return found

    def walk(self) -> dict[str, dict[date, Path]]:
        """The files of every source, by the key in their names. It looks into none of them."""
        found: defaultdict[str, dict[date, Path]] = defaultdict(dict)
        for path in (p for folder in self.folders() for p in _inside(folder)):
            if m := NAME.fullmatch(path.name):
                with suppress(ValueError):
                    day = date.fromisoformat(m[1])
                    if path == self.path(day, m[2]):
                        found[m[2]][day] = path
        return found

    def read(self, path: Path) -> Doc:
        data = bytes_of(path)
        try:
            return parse(data, day_of(path), self.zone)
        except ValueError:
            self.damaged.add(path)
            raise Damaged from None

    def add(
        self,
        said: Said,
        files: Mapping[date, Path],
        now: datetime,
        by: Callable[[Doc], Doc],
    ) -> dict[date, Path]:
        """Add what a source says now and ``files``, those it has, lack. ``by`` takes the secrets out of them first.
        Returns the files it has then. If one of them is damaged, none is changed."""
        docs = {day: self.read(path) for day, path in files.items()}
        before = {day: render(doc) for day, doc in docs.items()}
        docs = {day: by(doc) for day, doc in docs.items()}
        _join([e for _, doc in sorted(docs.items()) for e in doc.entries], said, docs)
        there = dict(files)
        unread = {UNREAD: str(said.unread)} if said.unread else {}
        for day, doc in sorted(docs.items()):
            about = {"note": _NOTE, **said.about, **unread}
            about |= {"day": f"{day} {self.zone.key}"}
            # In the order of time. The text knows whole seconds: within one, what stood there stays first.
            entries = sorted(doc.entries, key=lambda e: int(e.at.timestamp()))
            old = {"read": doc.about.get("read", "")}
            if render(Doc(said.title, about | old, entries)) == before.get(day):
                continue
            about["read"] = f"{now:%Y-%m-%d %H:%M}"
            there[day] = self.path(day, key_of(said.name))
            self._write(there[day], render(Doc(said.title, about, entries)))
        return there

    def gone(self, path: Path, since: date) -> None:
        """Say in a file that its source is no more."""
        doc = self.read(path)
        source = doc.about.get("source", "unknown")
        if _GONE not in source:
            doc.about["source"] = f"{source}{_GONE}{since}"
            self._write(path, render(doc))

    def change(self, path: Path, by: Callable[[str], str]) -> bool:
        """Take the secrets out of a file with ``by``. Returns whether it had any. In a file that something else changed,
        nothing else changes here either."""
        data = bytes_of(path)
        try:
            new = render(changed(self.read(path), by))
        except Damaged:
            new = by(data.decode("utf-8", "surrogateescape"))
            new = new.encode("utf-8", "surrogateescape")
        if new == data:
            return False
        self._write(path, new)
        return True

    def _write(self, path: Path, data: bytes) -> None:
        self._held()
        ensure_private_dir(path.parent, base=self.root)
        atomic_write(path, data)
        self.written += 1

    def _held(self) -> None:
        if not self._alone:
            raise RuntimeError("the folder is not held")

    def forget(self, files: Iterable[Path]) -> None:
        self._held()
        for path in files:
            if plan := fs.plan_removal(path, root=self.root):
                plan.apply()


def bytes_of(path: Path) -> bytes:
    """What a file of the text holds. ``FileNotFoundError`` if somebody forgot it just now."""
    try:
        return path.read_bytes()
    except FileNotFoundError:
        raise
    except OSError:
        raise HarnessError(UNREADABLE, paths=[path]) from None


def _inside(folder: Path) -> list[Path]:
    try:
        return sorted(folder.iterdir())
    except OSError:
        raise HarnessError(UNREADABLE, paths=[folder]) from None


def _join(there: list[Entry], said: Said, docs: dict[date, Doc]) -> None:
    """Put each piece that ``there`` lacks into the day of its time.

    A program can give an id out again, and a person can say the same words twice. So the pieces are counted: the text
    has each as often as its source had it at any time. Two files of one session can both have a piece, at the same
    moment."""
    have = Counter(map(same, there))
    now = {(same(e), e.at): e for e in sorted(said.entries, key=lambda e: e.at)}
    known = {what for what, _ in now}
    ids: defaultdict[tuple[str, str], list[Entry]] = defaultdict(list)
    for e in there:
        ids[e.key, e.who].append(e)
    for (what, _), e in now.items():
        of_id = ids[e.key, e.who]
        drafts = [old for old in of_id if STILL_OPEN in old.about.get("note", "")]
        if have[what]:
            have[what] -= 1
            for old in drafts:
                if same(old) == what:
                    old.about = e.about
        elif drafts := [old for old in drafts if same(old) not in known]:
            drafts[0].text, drafts[0].about = e.text, e.about
        else:
            if any(same(old) != what for old in of_id):
                notes = filter(None, (e.about.get("note"), _CHANGED))
                e = replace(e, about=e.about | {"note": "; ".join(notes)})
            docs.setdefault(e.at.date(), Doc("", {})).entries.append(e)
            of_id.append(e)
