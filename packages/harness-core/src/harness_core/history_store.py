"""The folder of the daily text: the files, a list per source of what stands in them, and the inventory of all sources.

What a source holds is put in as a whole. The order of writing lets every interruption be made good:

1. `unfinished.json` names the sources that are being written,
2. the list of each, with the digests of the new and of the replaced pieces,
3. the files of its days, then the owner's file of each of these days,
4. the list with the new digests only,
5. the inventory's entry, which the caller writes when all of this is on the disk.

Only the inventory says that a source is done. A run that ends before that does the source again. If the source is gone by
then, `recover` completes what was begun from the text itself.

Nothing a source no longer has leaves the text. It is marked in the list, and that is neither a fault nor work. A piece
leaves a text only if another one is proved to hold the same message, or if the owner asks to forget the thread.

Secrets are the one exception. A value can become known as one after it was written, and a rule can get better. `clean`
then puts a text in once more as it stands, with the secrets replaced, and what only the text still has is held against
today's rule whenever its source is written.
"""

import json
import re
import unicodedata
from collections import defaultdict
from collections.abc import Callable, Generator, Iterable, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Final, cast
from zoneinfo import ZoneInfo

from harness_core import fs, history_rules
from harness_core.errors import HarnessError
from harness_core.files import atomic_write, ensure_private_dir, read_state
from harness_core.history_known import holds
from harness_core.history_text import Day, Doc, Entry, Said, key_of, parse, render

__all__ = [
    "LISTS",
    "OWNER_FILE",
    "Inventory",
    "Placed",
    "Store",
    "Unreadable",
    "folder_of",
    "list_path",
    "read_list",
]

OWNER_FILE: Final = "_owner.md"
LISTS: Final = "lists"
_INVENTORY: Final = "sources.json"
_UNFINISHED: Final = "unfinished.json"
_NAME: Final = re.compile(r".*-([0-9a-f]{12})\.md")


class Unreadable(Exception):
    """A file that is not as this module wrote it. It is left alone and reported."""

    def __init__(self, path: Path) -> None:
        super().__init__()
        self.path = path


def folder_of(root: Path, day: date) -> Path:
    return root / f"{day:%Y}" / f"{day:%m}" / f"{day:%d}"


def list_path(root: Path, key: str) -> Path:
    return root / LISTS / key[:2] / f"{key}.json"


def read_list(root: Path, key: str) -> dict[str, Any]:
    path = list_path(root, key)
    try:
        found = read_state(path)
        if isinstance(found, dict) and isinstance(found.get("days", {}), dict):
            return cast(dict[str, Any], found)
    except HarnessError as exc:
        if exc.code != "state_file_invalid":
            raise
    raise Unreadable(path)


def _bytes(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _slug(text: str, width: int) -> str:
    plain = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", plain.lower()).strip("-")[:width].strip("-")


# --- the inventory -------------------------------------------------------------------------------------------------


class Inventory:
    """Which revision of each source is in the text."""

    def __init__(self, root: Path) -> None:
        self.path = root / _INVENTORY
        found = read_state(self.path)
        if not isinstance(found, dict) or not all(
            isinstance(entry, dict) for entry in found.values()
        ):
            raise HarnessError("history_inventory_invalid", paths=[self.path])
        self.entries = cast(dict[str, dict[str, Any]], found)
        self._stored = self._data() if found else b""

    def _data(self) -> bytes:
        return json.dumps(self.entries, sort_keys=True).encode()

    def save(self) -> None:
        data = self._data()
        if data != self._stored:
            atomic_write(self.path, data)
            self._stored = data

    def total(self, name: str) -> int:
        return sum(cast(int, e.get(name, 0)) for e in self.entries.values())


# --- writing -------------------------------------------------------------------------------------------------------


@dataclass(slots=True)
class Placed:
    """Where a source stands in the text: how many files, and its newest day."""

    files: int = 0
    day: str = ""


@dataclass(slots=True)
class _Plan:
    """What has to be written for one source."""

    name: str
    key: str
    before: dict[str, Any]
    after: dict[str, Any]
    was: dict[str, dict[str, str]] = field(default_factory=dict[str, dict[str, str]])
    names: dict[str, str] = field(default_factory=dict[str, str])
    texts: list[tuple[Path, bytes]] = field(default_factory=list[tuple[Path, bytes]])
    remove: list[Path] = field(default_factory=list[Path])
    owner: dict[date, list[Entry]] = field(default_factory=dict[date, list[Entry]])
    pieces: int = 0
    unchanged: int = 0
    gone: int = 0

    @property
    def changed(self) -> bool:
        return bool(self.texts or self.remove or self.after != self.before)

    def placed(self) -> Placed:
        days = [n for n, day in self.after["days"].items() if day["file"]]
        return Placed(len(days), max(days, default=""))

    def between(self) -> dict[str, Any]:
        """The list while the texts are replaced: both digests are right, and so are both names of a file."""
        days: dict[str, dict[str, Any]] = {}
        for n, day in self.after["days"].items():
            old = {"was": self.was.get(n), "file_was": self.names.get(n)}
            days[n] = {**day, **{k: v for k, v in old.items() if v}}
        return {**self.after, "days": days}


class Store:
    def __init__(
        self, root: Path, zone: ZoneInfo, redact: Callable[[str], str]
    ) -> None:
        self.root, self.zone, self.redact = root, zone, redact
        self.written = self.unchanged = self.gone = self.pieces = self.cleaned = 0
        self.cleaned_days: set[date] = set()
        self.unreadable: list[Path] = []
        found = read_state(root / _UNFINISHED)
        names = found.get("sources", []) if isinstance(found, dict) else None
        if not isinstance(names, list):
            raise HarnessError("history_state_invalid", paths=[root / _UNFINISHED])
        self._unfinished = self._noted = frozenset(cast(list[str], names))

    # --- one source at a time -----------------------------------------------------------------------------------------

    def put(self, batch: Sequence[Said]) -> dict[str, Placed]:
        """Bring the text to what these sources hold. Returns those that are now in it completely."""
        plans: list[_Plan] = []
        for said in batch:
            with self._reporting():
                plans.append(self._plan(said))
        late = self._write(plans)
        self.gone += sum(plan.gone for plan in plans)
        self.pieces += sum(plan.pieces for plan in plans)
        self.unchanged += sum(plan.unchanged for plan in plans)
        return {plan.name: plan.placed() for plan in plans if plan.name not in late}

    def _write(self, plans: Sequence[_Plan]) -> set[str]:
        """Returns the sources that are not in the text completely."""
        busy = [plan for plan in plans if plan.changed]
        late: set[str] = set()
        if busy:
            names = {plan.name for plan in busy}
            self._note(self._unfinished | names)
            for plan in busy:
                self._write_list(plan.key, plan.between())
            for plan in busy:
                for path, data in plan.texts:
                    ensure_private_dir(path.parent, base=self.root)
                    atomic_write(path, data)
                    self.written += 1
                self._remove(plan.remove)
            late = self._owners({plan.name: plan.owner for plan in busy})
            for plan in busy:
                if (plan.was or plan.names) and plan.name not in late:
                    self._write_list(plan.key, plan.after)
            self._unfinished = self._unfinished - names | late
        return late

    def holding(self, values: Iterable[str] | None) -> Generator[str]:
        """The keys of the texts that can hold one of ``values``, in what was said or in a list. ``None`` names all."""
        forms: set[bytes] | None = None
        if values is not None:
            forms = {f.encode() for v in values for f in (v, json.dumps(v)[1:-1])}
        found: set[str] = set()
        for pattern in ("[0-9]*/*/*/*.md", f"{LISTS}/*/*.json"):
            for path in sorted(self.root.glob(pattern)):
                name = _NAME.fullmatch(path.name)
                key = name[1] if name else path.stem
                if key in found or path.name == OWNER_FILE:
                    continue
                if forms is None or holds(path.read_bytes(), forms):
                    found.add(key)
                    yield key

    def clean(self, key: str) -> bool:
        """Put one text in once more as it stands, with every secret replaced that is known by now. A secret in the title
        is in the names of the files too, so they get new ones. Returns whether it could be done."""
        with self._reporting():
            said = self._as_written(key)
            before = {e.key: e.digest() for d in said.days.values() for e in d.entries}
            said.protect(self.redact)
            for day, new in said.days.items():
                if n := sum(e.digest() != before[e.key] for e in new.entries):
                    self.cleaned += n
                    self.cleaned_days.add(day)
            return not self._write([self._plan(said)])
        return False

    def _as_written(self, key: str) -> Said:
        """What the text holds, as if it were its own source."""
        listed = read_list(self.root, key)
        if not listed:
            raise Unreadable(list_path(self.root, key))
        said = Said(listed["thread"], listed["title"], listed["about"])
        for number, told in listed["days"].items():
            new = said.day(day := date.fromisoformat(number))
            new.left_out.update(told["left_out"])
            if not told["file"]:
                continue
            path = folder_of(self.root, day) / told["file"]
            doc = self.read(path, day)
            have = {e.key: e for e in doc.entries} if doc else {}
            for row in told["entries"]:
                entry = have.get(row["key"])
                if entry is None or entry.digest() != row["digest"]:
                    raise Unreadable(path)
                entry.at = datetime.fromisoformat(row["at"]).astimezone(self.zone)
                entry.kind, entry.origin = row["kind"], row["id"]
                entry.open, entry.gone = "open" in row, "gone" in row
                new.entries.append(entry)
            new.files |= doc.files if doc else set()
        return said

    def close(self) -> None:
        """What is still named after this could not be completed."""
        self._note(self._unfinished)

    def recover(self) -> None:
        """Complete what an earlier run began, from the text alone: the source may be gone."""
        for name in sorted(self._unfinished):
            with self._reporting():
                key = key_of(name)
                listed = read_list(self.root, key)
                owner = self._settle(listed)
                if not self._owners({name: owner}):
                    if listed:
                        # The heads can differ from file to file. The next to put it in goes through all of them.
                        self._write_list(key, {**listed, "rules": ""})
                    self._unfinished -= {name}

    def _settle(self, listed: dict[str, Any]) -> dict[date, list[Entry]]:
        """Make a list say what the texts hold, whichever of the two writes was the last. Returns the owner's part."""
        owner: dict[date, list[Entry]] = {}
        for name, told in list(listed.get("days", {}).items()):
            day = date.fromisoformat(name)
            was, before = told.pop("was", {}), told.pop("file_was", None)
            path = folder_of(self.root, day) / (told["file"] or "-")
            doc = self.read(path, day) if told["file"] else None
            if before and doc:
                self._remove([path.with_name(before)])
            elif before:
                told["file"], path = before, path.with_name(before)
                doc = self.read(path, day)
            have = {e.key: e.digest() for e in doc.entries} if doc else {}
            rows: list[dict[str, Any]] = []
            for row in told["entries"]:
                if (digest := have.get(row["key"])) is None:
                    continue
                if digest not in (row["digest"], was.get(row["key"])):
                    raise Unreadable(path)
                rows.append({**row, "digest": digest})
            told["entries"] = rows
            if doc is None:
                del listed["days"][name]
            owner[day] = _owners_part(doc) if doc else []
        return owner

    def differs(self, said: Said) -> bool:
        """Whether the text is not what this source holds."""
        try:
            plan = self._plan(said)
        except Unreadable as exc:
            self.unreadable.append(exc.path)
            return False
        return bool(plan.texts or plan.remove or plan.gone)

    def agrees(self, name: str) -> bool:
        """Whether the files of a source are as its list says, and the owner's files have the owner's part of them. A
        file that cannot be read is reported as that."""
        try:
            return self._agrees(name)
        except Unreadable as exc:
            self.unreadable.append(exc.path)
            return True

    def _agrees(self, name: str) -> bool:
        for number, told in read_list(self.root, key_of(name)).get("days", {}).items():
            if told["file"]:
                day = date.fromisoformat(number)
                folder = folder_of(self.root, day)
                doc = self.read(folder / told["file"], day)
                rows = [(row["key"], row["digest"]) for row in told["entries"]]
                if doc is None or rows != [(e.key, e.digest()) for e in doc.entries]:
                    return False
                part = {(e.key, e.digest()) for e in _owners_part(doc)}
                own = self.read(folder / OWNER_FILE, day) if part else None
                if part and (
                    own is None
                    or not part <= {(e.key, e.digest()) for e in own.entries}
                ):
                    return False
        return True

    def files_of(self, names: Iterable[str]) -> list[Path]:
        keys = sorted(map(key_of, names))
        found = [p for k in keys for p in self.root.glob(f"[0-9]*/*/*/*-{k}.md")]
        return [
            *sorted(found),
            *(p for k in keys if (p := list_path(self.root, k)).exists()),
        ]

    def remove_all(self, names: Iterable[str]) -> list[Path]:
        names = set(names)
        found = self.files_of(names)
        days = {
            date(*map(int, path.parts[-4:-1])) for path in found if path.suffix == ".md"
        }
        nothing: dict[date, list[Entry]] = {day: [] for day in days}
        if self._owners(dict.fromkeys(names, nothing)):
            raise HarnessError("history_file_unreadable", paths=self.unreadable)
        self._remove(found)
        self._note(self._unfinished - names)
        return found

    # --- what has to be written -------------------------------------------------------------------------------------

    def _plan(self, said: Said) -> _Plan:
        if not said.safe:
            raise ValueError("secrets were not replaced")
        key = key_of(said.name)
        before = read_list(self.root, key)
        days = cast(dict[str, dict[str, Any]], before.get("days", {}))
        after: dict[str, Any] = {
            "thread": said.name,
            "title": said.title,
            "about": said.about,
            "rules": history_rules.VERSION,
            "days": {},
        }
        plan = _Plan(said.name, key, before, after)
        # A piece can move to another day, so what is gone is known only for the whole source.
        here = said.proved | {e.key for d in said.days.values() for e in d.entries}
        same_head = all(before.get(k) == after[k] for k in ("title", "about", "rules"))
        for day in sorted({*said.days, *map(date.fromisoformat, days)}):
            new, old = said.days.get(day) or Day(), days.get(str(day), {})
            plan.pieces += len(new.entries)
            rows = [_row(e) for e in new.entries]
            fresh = {e.key: e for e in new.entries}
            for row in old.get("entries", ()):
                if row["key"] not in here:
                    plan.gone += "gone" not in row
                    rows.append({**row, "gone": True})
            rows.sort(key=lambda row: cast(str, row["at"]))
            told: dict[str, Any] = {
                "file": old.get("file"),
                "entries": rows,
                "left_out": dict(sorted(new.left_out.items())),
            }
            name = cast(str | None, told["file"])
            path = folder_of(self.root, day) / name if name else None
            there = path is not None and path.exists()
            if same_head and not new.files and told == old and there == bool(path):
                plan.unchanged += there
                after["days"][str(day)] = old
                continue
            doc = Doc(said.title, {**said.about, "day": f"{day} {self.zone.key}"})
            data, named = self._merge(doc, day, path, rows, fresh, old, plan)
            doc.files |= new.files
            if doc.entries or doc.files:
                if path is None or named:
                    old_path, path = (
                        path,
                        folder_of(self.root, day) / _file_name(doc, key),
                    )
                    told["file"] = path.name
                    if old_path and old_path != path:
                        plan.remove.append(old_path)
                        plan.names[str(day)] = old_path.name
                        data = None
                if (text := render(doc)) != data:
                    plan.texts.append((path, text))
                    plan.owner[day] = _owners_part(doc)
                else:
                    plan.unchanged += 1
            else:
                told["file"] = None
                if path and there:
                    plan.remove.append(path)
                    plan.owner[day] = []
            if told["file"] or told["left_out"]:
                after["days"][str(day)] = told
        return plan

    def _merge(
        self,
        doc: Doc,
        day: date,
        path: Path | None,
        rows: list[dict[str, Any]],
        fresh: Mapping[str, Entry],
        old: dict[str, Any],
        plan: _Plan,
    ) -> tuple[bytes | None, bool]:
        """Fill ``doc`` with what the source has and what only the text still has. Returns the file as it is, and whether
        its title names a secret, which is then in the file's name too.

        A piece the source still has can have changed there. One that only the text has must be as it was written."""
        data = _bytes(path) if path else None
        text = None if data is None else self._parse(cast(Path, path), data, day)
        if text and text.about.get("thread") != doc.about["thread"]:
            raise Unreadable(cast(Path, path))
        have = {e.key: e for e in text.entries} if text else {}
        was = cast(dict[str, str], old.get("was", {}))
        for row in rows:
            entry = fresh.get(row["key"])
            if entry is None:
                entry = have.get(row["key"])
                before = entry.digest() if entry else ""
                if entry is None or before not in (row["digest"], was.get(row["key"])):
                    raise Unreadable(path or list_path(self.root, plan.key))
                entry.text = self.redact(entry.text)
                row["digest"] = entry.digest()
                if row["digest"] != before:
                    plan.was.setdefault(str(day), {})[entry.key] = before
                entry.at = datetime.fromisoformat(row["at"]).astimezone(self.zone)
            doc.entries.append(entry)
        doc.files = {self.redact(name) for name in text.files} if text else set()
        now = {row["key"]: row["digest"] for row in rows}
        replaced = {
            k: digest for k, e in have.items() if now.get(k) != (digest := e.digest())
        }
        if replaced:
            plan.was.setdefault(str(day), {}).update(replaced)
        return data, text is not None and self.redact(text.title) != text.title

    # --- files -----------------------------------------------------------------------------------------------------

    def _parse(self, path: Path, data: bytes, day: date) -> Doc:
        try:
            return parse(data, day, self.zone)
        except ValueError:
            raise Unreadable(path) from None

    def read(self, path: Path, day: date) -> Doc | None:
        data = _bytes(path)
        return None if data is None else self._parse(path, data, day)

    def _owners(self, parts: Mapping[str, dict[date, list[Entry]]]) -> set[str]:
        """Replace the part of each source in the owner's file of each day. Returns the sources whose part could not be
        written."""
        by_day: defaultdict[date, dict[str, list[Entry]]] = defaultdict(dict)
        for name, days in parts.items():
            for day, entries in days.items():
                by_day[day][name] = entries
        late: set[str] = set()
        for day, mine in sorted(by_day.items()):
            path = folder_of(self.root, day) / OWNER_FILE
            data = _bytes(path)
            try:
                old = None if data is None else self._parse(path, data, day)
            except Unreadable:
                self.unreadable.append(path)
                late |= {name for name, entries in mine.items() if entries}
                continue
            rest = [
                e for e in (old.entries if old else ()) if e.about["thread"] not in mine
            ]
            # Within one second a thread keeps its order, and the threads stand by their ids. So nothing moves later.
            entries = sorted(
                (*rest, *(e for one in mine.values() for e in one)),
                key=lambda e: (int(e.at.timestamp()), e.about["thread"]),
            )
            if entries:
                about = {"day": f"{day} {self.zone.key}"}
                text = render(Doc("The owner's words", about, entries))
                if text != data:
                    ensure_private_dir(path.parent, base=self.root)
                    atomic_write(path, text)
                    self.written += 1
            elif data is not None:
                self._remove([path])
        return late

    def _write_list(self, key: str, listed: dict[str, Any]) -> None:
        path = list_path(self.root, key)
        ensure_private_dir(path.parent, base=self.root)
        # In the order given: a text is written from here once its source is gone, and must stay the same.
        atomic_write(path, json.dumps(listed).encode())

    def _note(self, names: frozenset[str]) -> None:
        self._unfinished = names
        if names != self._noted:
            data = json.dumps({"sources": sorted(names)}).encode()
            atomic_write(self.root / _UNFINISHED, data)
            self._noted = names

    def _remove(self, paths: Iterable[Path]) -> None:
        for path in paths:
            if plan := fs.plan_removal(path, root=self.root):
                plan.apply()

    @contextmanager
    def _reporting(self) -> Generator[None]:
        try:
            yield
        except Unreadable as exc:
            self.unreadable.append(exc.path)

    def counted(self) -> dict[str, int]:
        """How many files of each source there are, by the key in their names. It costs no look into any of them."""
        found: defaultdict[str, int] = defaultdict(int)
        for path in self.root.glob("[0-9]*/*/*/*.md"):
            if m := _NAME.fullmatch(path.name):
                found[m[1]] += 1
        return found


def _row(entry: Entry) -> dict[str, Any]:
    row = {
        "key": entry.key,
        "id": entry.origin,
        "kind": entry.kind,
        "who": entry.who,
        "at": entry.at.astimezone(UTC).isoformat(timespec="milliseconds"),
        "digest": entry.digest(),
    }
    marks = {"open": entry.open, "gone": entry.gone}
    return row | {name: True for name, there in marks.items() if there}


def _file_name(doc: Doc, key: str) -> str:
    parts = (
        f"{doc.entries[0].at:%H%M}" if doc.entries else "0000",
        _slug(doc.about["project"], 24),
        _slug(doc.title, 60),
        key,
    )
    return "-".join(filter(None, parts)) + ".md"


def _owners_part(doc: Doc) -> list[Entry]:
    """What the owner said in this text, each piece with the place it comes from."""
    where = {"in": f"{doc.about['project']} / {doc.title}"}
    where["thread"] = doc.about["thread"]
    return [
        Entry(e.key, e.at, e.who, e.text, {**where, **e.about})
        for e in doc.entries
        if e.who == "Owner"
    ]
