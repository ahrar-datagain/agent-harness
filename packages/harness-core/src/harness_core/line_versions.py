"""What people chose for each model line on this machine."""

import json
import sqlite3
import tempfile
from collections.abc import Callable, Mapping
from contextlib import closing
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from functools import cached_property
from pathlib import Path
from typing import Any, Final, NamedTuple

from harness_core import actor, files, paths
from harness_core.catalog import (
    Catalog,
    Listed,
    newest_of,
    version_key,
)
from harness_core.errors import HarnessError

type Key = tuple[str, str]

PEOPLE: Final = ("lead", "owner")
CHOOSE: Final = ("use", "pin")
MAX_REASON = 500


def _time(name: str) -> str:
    """What nobody could write as a day is damage, like a word that nobody knows."""
    return f"{name} REAL NOT NULL CHECK({name} BETWEEN 0 AND 253402300799)"


# SQLite asks all of it on writing. Whoever reads asks it once more (`_read`).
_SCHEMA: Final = f"""
CREATE TABLE began({_time("at")}) STRICT;
CREATE TABLE versions(instance TEXT NOT NULL,line TEXT NOT NULL,model TEXT NOT NULL,
  offered TEXT NOT NULL CHECK(offered IN ('yes','old','no')),
  place INTEGER DEFAULT 0,begun REAL DEFAULT 0,forgiven REAL DEFAULT 0,noted REAL DEFAULT 0,
  passed_at REAL,passed_why TEXT,passed_runs TEXT,failed_at REAL,failed_why TEXT,failed_runs TEXT,
  PRIMARY KEY(instance,line,model)) STRICT;
CREATE TABLE words(n INTEGER PRIMARY KEY,{_time("at")},
  instance TEXT NOT NULL,line TEXT NOT NULL,model TEXT NOT NULL CHECK(model<>''),
  word TEXT NOT NULL CHECK(word IN ('use','pin','back','allow','release')),
  by TEXT NOT NULL CHECK(by IN ('lead','owner')),
  thread TEXT NOT NULL,why TEXT NOT NULL CHECK(why<>'')) STRICT;
"""


def _given(columns: int) -> str:
    return ",".join(f"value->>{n}" for n in range(columns))


_NAMES: Final = {
    "began": "at",
    "versions": "instance,line,model,offered",
    "words": "n,at,instance,line,model,word,by,thread,why",
}
"""A store that a newer harness has written can have more columns than these. So each row is read and put in by name."""
_KEEP: Final = f"""INSERT INTO versions({_NAMES["versions"]},place,begun,forgiven,noted)
  SELECT {_given(4)},0,0,0,0 FROM json_each(?) WHERE true
  ON CONFLICT(instance,line,model) DO UPDATE SET offered=excluded.offered"""
_SAID: Final = f"""INSERT INTO words(at,instance,line,model,word,by,thread,why)
  SELECT {_given(8)} FROM json_each(?) ORDER BY key"""


def now() -> datetime:
    return datetime.now(UTC)


class Word(NamedTuple):
    at: float
    model: str
    word: str
    by: str
    thread: str
    why: str


class Answer(NamedTuple):
    model: str | None
    why: str


@dataclass(frozen=True)
class Line:
    versions: Mapping[str, str] = field(default_factory=dict[str, str])
    words: tuple[Word, ...] = ()

    @cached_property
    def choice(self) -> Word | None:
        """What a person chose and has not given back."""
        given_back: set[str] = set()
        for said in reversed(self.words):
            if said.word in CHOOSE:
                return None if said.model in given_back else said
            if said.word == "release":
                return None
            if said.word == "back":
                given_back.add(said.model)
        return None

    @cached_property
    def left(self) -> dict[str, Word]:
        """What a person left and did not take back in. It is served to nobody, unless a
        person chooses it all the same."""
        last = {w.model: w for w in self.words if w.word in ("back", "allow")}
        return {model: said for model, said in last.items() if said.word == "back"}

    def names(self, listed: Listed | None) -> dict[str, bool]:
        """What T3 lists, and whether it calls it old. If its list cannot be read, the last
        one that could be read counts."""
        if listed is not None:
            return {m.key: m.legacy for m in listed.models}
        return {m: v == "old" for m, v in self.versions.items() if v != "no"}

    def answer(self, listed: Listed | None) -> Answer:
        names = self.names(listed)
        if self.choice and self.choice.model in names:
            return Answer(self.choice.model, "chosen")
        eligible = names.keys() - self.left.keys()
        current = [m for m in eligible if not names[m]]
        model = newest_of(current or eligible)
        return Answer(model, "newest" if model else "left" if names else "missing")

    def refusal(
        self, listed: Listed | None, word: str, model: str, by: str
    ) -> str | None:
        choice, before = self.choice, self.left.get(model)
        names = self.names(listed)
        if by != "owner":
            ends = word in (*CHOOSE, "release") or (choice and choice.model == model)
            if choice and choice.by == "owner" and ends:
                return "owner"
            if before and before.by == "owner" and word != "release":
                return "owner"
        if word == "release":
            return None if choice else "not_held"
        if word in CHOOSE:
            unknown = "no_list" if listed is None else "not_listed"
            return None if model in names else unknown
        if word == "allow":
            return None if before else "not_sent_back"
        chosen = choice and choice.model == model
        gone = before and before.by in (by, "owner") and not chosen
        if gone or (model not in self.versions and model not in names):
            return "never_here"
        left = self.after(Word(0, model, word, by, "", ""), listed)
        return None if left.answer(listed).model else "nothing_left"

    def after(self, word: Word, listed: Listed | None) -> Line:
        names = self.names(listed)
        versions = dict.fromkeys(self.versions, "no")
        versions.update({m: "old" if old else "yes" for m, old in names.items()})
        return Line(versions, (*self.words, word))


def two_readings(key: Key, model: str, names: Mapping[str, bool]) -> bool:
    """A version that is called like its line, beside others. Nobody can tell which one a
    command means, and no other name of it does better."""
    return model == key[1] and model in names and len(names) > 1


def store() -> Path:
    """In a folder of its own, so that a person can put it aside with everything beside it."""
    return paths.resolve().data / "model-versions/versions.sqlite3"


@dataclass(frozen=True)
class Record:
    lines: Mapping[Key, Line] = field(default_factory=dict[Key, Line])
    broken: str = ""
    """Why it can't be read."""
    closed: bool = False
    """It may well be whole, and only can't be opened."""

    def line(self, key: Key) -> Line:
        return self.lines.get(key) or Line()

    def notes(self) -> list[str]:
        """What everybody has to know while it cannot be read."""
        if not self.broken:
            return []
        way = (
            "Look at the disk and at the rights of its folder"
            if self.closed
            else f"To begin anew, move this folder away: {store().parent}. What people decided stays in that folder"
        )
        return [
            f"The record of the model versions {self.broken}: {store()}. Until that is settled each line gives "
            f"the newest version that T3 lists, even one that the owner left. {way}."
        ]


def _why(exc: Exception) -> str:
    return getattr(exc, "sqlite_errorname", "") or type(exc).__name__


def _busy(exc: Exception) -> bool:
    return _why(exc).startswith(("SQLITE_BUSY", "SQLITE_LOCKED"))


def _all(db: sqlite3.Connection, table: str) -> list[Any]:
    return db.execute(f"SELECT {_NAMES[table]} FROM {table} ORDER BY 1").fetchall()


def _read(db: sqlite3.Connection) -> Record:
    """What is wrong is said in one line, and SQLite uses several. SQLite leaves the rules of a table out for whoever may only
    read a file, so what was read goes through the same tables once more."""
    if (found := db.execute("PRAGMA quick_check(1)").fetchone()[0]) != "ok":
        return Record(broken=f"is damaged ({' '.join(found.split())})")
    tables = {name: _all(db, name) for name in _NAMES}

    versions: dict[Key, dict[str, str]] = {}
    words: dict[Key, list[Word]] = {}
    try:
        with closing(sqlite3.connect(":memory:")) as rules:
            rules.executescript(_SCHEMA)
            for name, rows in tables.items():
                names = _NAMES[name]
                again = f"INSERT INTO {name}({names}) SELECT {_given(names.count(',') + 1)} FROM json_each(?)"
                # harness: allow-loop-io three tables in memory, one statement for each
                rules.execute(again, (json.dumps(rows),))
        for i, line, model, offered in tables["versions"]:
            versions.setdefault((i, line), {})[model] = offered
        for _, at, i, line, *row in tables["words"]:
            words.setdefault((i, line), []).append(Word(at, *row))
    except (ValueError, TypeError, sqlite3.Error) as exc:
        return Record(broken=f"is damaged ({exc})")
    keys = versions.keys() | words.keys()
    lines = {k: Line(versions.get(k, {}), tuple(words.get(k, ()))) for k in keys}
    return Record(lines)


def load(wait: float = 2) -> Record:
    """What everybody reads. One that is being written is no broken one. An empty file is damage too, because a record is never
    put there before it is complete."""
    try:
        store().stat()
        with closing(
            files.open_sqlite(store(), timeout=wait, isolation_level=None)
        ) as db:
            db.execute("BEGIN")
            return _read(db)
    except FileNotFoundError:
        return Record()
    except (sqlite3.Error, OSError) as exc:
        if _busy(exc):
            raise HarnessError("line_versions_busy") from None
        if _why(exc).startswith(("SQLITE_CORRUPT", "SQLITE_NOTADB", "SQLITE_ERROR")):
            return Record(broken=f"is damaged ({_why(exc)})")
        return Record(broken=f"cannot be opened ({_why(exc)})", closed=True)


def _put(db: sqlite3.Connection, was: Record, then: Record) -> None:
    rows = [
        (*key, m, v)
        for key, line in then.lines.items()
        for m, v in line.versions.items()
        if was.line(key).versions.get(m) != v
    ]
    said = [
        (w.at, *key, w.model, w.word, w.by, w.thread, w.why)
        for key, line in then.lines.items()
        for w in line.words[len(was.line(key).words) :]
    ]
    if rows:
        db.execute(_KEEP, (json.dumps(rows),))
    if said:
        db.execute(_SAID, (json.dumps(said),))


def _begin(change: Callable[[Record], Record]) -> Record | None:
    """The first record, or None if another session was faster. It is made elsewhere and put
    there as a whole, so one that is empty or half is always a damaged one."""
    then = change(Record())
    with tempfile.TemporaryDirectory() as folder:
        made = Path(folder) / "made"
        with closing(sqlite3.connect(made, isolation_level=None)) as db:
            files.share_sqlite(db)
            db.executescript(_SCHEMA)
            db.execute("INSERT INTO began(at) VALUES(?)", (now().timestamp(),))
            _put(db, Record(), then)
            then = _read(db)
        files.ensure_private_dir(store().parent)
        return (
            then
            if files.atomic_write(store(), made.read_bytes(), replace=False)
            else None
        )


def write(change: Callable[[Record], Record], *, wait: float = 2) -> Record:
    """The only way to write. `change` gets what stands there now and gives what should.

    Nobody else can write until it is done. No list of T3 is read under this lock."""
    if load(wait).broken:
        raise HarnessError("line_versions_unreadable")
    if not files.may_write(store()):
        raise HarnessError("line_versions_readonly")
    try:
        if not store().exists() and (begun := _begin(change)):
            return begun
        with closing(
            files.open_sqlite(store(), write=True, timeout=wait, isolation_level=None)
        ) as db:
            db.execute("BEGIN IMMEDIATE")
            if (was := _read(db)).broken:
                raise HarnessError("line_versions_unreadable")
            _put(db, was, change(was))
            then = _read(db)
            db.execute("COMMIT")
            return then
    except (sqlite3.Error, OSError) as exc:
        what = "busy" if _busy(exc) else "not_written"
        raise HarnessError(f"line_versions_{what}") from None


def say(
    snapshot: Catalog, word: str, target: str, *, by: str, reason: str
) -> tuple[Key, str, bool, Line]:
    if by not in PEOPLE:
        raise HarnessError("line_versions_by")
    if not reason.strip() or not reason.isprintable() or len(reason) > MAX_REASON:
        raise HarnessError("line_versions_reason")
    instance, _, asked = target.partition("/")
    key = (instance, snapshot.line_of(instance, asked))
    listed = snapshot.listed(*key)
    thread = actor.current_actor().thread_id or ""
    model = version_key(asked)
    already = False

    def change(record: Record) -> Record:
        nonlocal model, already
        if not asked or not (key in record.lines or (listed and listed.models)):
            raise HarnessError("line_versions_unknown_line")
        line = record.line(key)
        choice = line.choice
        if word == "release" and choice:
            model = choice.model
        elif word != "release" and two_readings(key, model, line.names(listed)):
            raise HarnessError("line_versions_two_readings")
        already = bool(
            choice and (choice.word, choice.model, choice.by) == (word, model, by)
        )
        if already:
            return record
        if code := line.refusal(listed, word, model, by):
            raise HarnessError(f"line_versions_{code}")
        said = Word(now().timestamp(), model, word, by, thread, reason)
        return replace(record, lines={**record.lines, key: line.after(said, listed)})

    result = write(change)
    return key, model, already, result.line(key)
