"""What is known of each version of a model line here, what people said about it, and the one
answer to which version is used.

Nothing says which one is in use. `Line.answer` works that out each time, from T3's list, what
a look found out and what people said. Everybody who needs a version asks it. So there is
nothing to keep in step, and nobody serves one that failed while a better one is listed.

A look finds two facts about a version, that it **passed** and that it **failed**, each with
the runs that show it. Taking one back never touches the other. The words of people are a list
that is only added to, because there the last one counts.

If the record cannot be read, a line gives the newest version that T3 lists, as before there
was a record, and everybody who asks is told so. There is no copy. What our runs show comes
back by itself, what people said does not.
"""

import json
import sqlite3
import sys
import tempfile
from collections.abc import Callable, Mapping
from contextlib import closing
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from functools import cached_property
from pathlib import Path
from typing import Any, Final, NamedTuple, cast

from harness_core import files, host, paths
from harness_core.catalog import (
    Catalog,
    Listed,
    is_newer,
    model_line,
    newest_of,
    one_of_each,
    version_key,
)
from harness_core.errors import HarnessError
from harness_core.version_evidence import Proof

type Key = tuple[str, str]

PEOPLE: Final = ("lead", "owner")
CHOOSE: Final = ("use", "pin")
MAX_REASON = 500


def _time(name: str) -> str:
    # What nobody could write as a day is damage, like a word that nobody knows.
    return f"{name} REAL NOT NULL CHECK({name} BETWEEN 0 AND 253402300799)"


def _fact(name: str, whys: str) -> str:
    return f"""{name}_at REAL CHECK({name}_at BETWEEN 0 AND 253402300799),
  {name}_why TEXT CHECK({name}_why IN ({whys})) CHECK(({name}_why IS NULL)=({name}_at IS NULL)),
  {name}_runs TEXT CHECK(json_valid({name}_runs) AND json_array_length({name}_runs)>0) CHECK(({name}_runs IS NULL)=({name}_at IS NULL))"""


# SQLite asks all of it on writing. Whoever reads asks it once more (`_read`).
_SCHEMA: Final = f"""
CREATE TABLE began({_time("at")}) STRICT;
CREATE TABLE versions(instance TEXT NOT NULL,line TEXT NOT NULL,model TEXT NOT NULL,
  offered TEXT NOT NULL CHECK(offered IN ('yes','old','no')),
  place INTEGER NOT NULL CHECK(place>=0),{_time("begun")},{_time("forgiven")},{_time("noted")},
  {_fact("passed", "'trial','worked_here'")},{_fact("failed", "'breaks_rules','does_not_start'")},
  PRIMARY KEY(instance,line,model)) STRICT;
CREATE TABLE words(n INTEGER PRIMARY KEY,{_time("at")},
  instance TEXT NOT NULL,line TEXT NOT NULL,model TEXT NOT NULL CHECK(model<>''),
  word TEXT NOT NULL CHECK(word IN ('use','pin','back','allow','release')),
  by TEXT NOT NULL CHECK(by IN ('lead','owner')),
  thread TEXT NOT NULL,why TEXT NOT NULL CHECK(why<>'')) STRICT;
"""


def _given(columns: int) -> str:
    return ",".join(f"value->>{n}" for n in range(columns))


_KEEP: Final = f"INSERT OR REPLACE INTO versions SELECT {_given(14)} FROM json_each(?)"
_SAID: Final = f"""INSERT INTO words(at,instance,line,model,word,by,thread,why)
  SELECT {_given(8)} FROM json_each(?) ORDER BY key"""


def switched_on() -> bool:
    """Whether this machine follows model versions at all. Not unless `host.toml` says so.

    Otherwise nothing is read, written or said, and a line gives what T3 lists as newest."""
    try:
        part = host.settings(paths.resolve()).get("model_versions")
    except HarnessError:
        return False
    return isinstance(part, dict) and cast(dict[str, object], part).get("on") is True


def trouble(config: paths.HarnessPaths | None = None) -> str:
    """What is wrong with `host.toml`, if it is there and does not say whether this machine
    follows them. One slip in it must not end every choice without a word."""
    why = ""
    try:
        part = host.settings(config := config or paths.resolve()).get("model_versions")
        on = cast(dict[str, object], part).get("on") if isinstance(part, dict) else None
        if part is not None and not isinstance(on, bool):
            why = "[model_versions] needs on = true or on = false"
    except HarnessError as exc:
        why = str(exc.detail.get("reason", "")).replace("_", " ")
        if known := str(exc.detail.get("known", "")).replace(".", ", "):
            why += f", known are {known}"
    if not (config and why):
        return ""
    return f"{config.host_toml} is not valid ({why}). Until it is corrected, no model version is followed here: no choice and no trial holds, and each line gives the newest version that T3 lists."


def now() -> datetime:
    return datetime.now(UTC)


# --- one line -------------------------------------------------------------------------


class Fact(NamedTuple):
    """What a look found out about a version, and the runs that show it."""

    at: float
    why: str
    runs: tuple[Proof, ...]


@dataclass(frozen=True)
class Version:
    offered: str = "yes"  # by the last list that could be read: yes, old or no
    place: int = 0  # among the untried. 0 until a look that can judge has given it one
    begun: float = 0  # its trial, and what it did well, count from then
    forgiven: float = 0  # what it did badly counts from then, at first from always
    noted: float = 0  # when somebody last took a line about it away
    passed: Fact | None = None
    failed: Fact | None = None


class Word(NamedTuple):
    at: float
    model: str
    word: str
    by: str
    thread: str
    why: str


class Answer(NamedTuple):
    model: str | None
    why: str  # chosen, passed, untried, failed, or left if there is none


@dataclass(frozen=True)
class Line:
    versions: Mapping[str, Version] = field(default_factory=dict[str, Version])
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

    @cached_property
    def judged(self) -> list[str]:
        """The versions that a look asks our runs about."""
        chosen = self.choice and self.choice.model
        return [m for m in self.versions if m not in self.left or m == chosen]

    def chosen(self, model: str, now: float) -> float:
        """When a person chose this version, or 0. A word by a clock that was ahead is none
        yet, so it hides nothing."""
        choice = self.choice
        return choice.at if choice and choice.model == model and choice.at <= now else 0

    def knew(self, model: str, now: float) -> bool:
        """Whether a person chose this version when it had failed already."""
        failed = self.versions[model].failed
        return bool(failed and failed.at <= self.chosen(model, now))

    @cached_property
    def unchosen(self) -> Line:
        """The line as it would be if nobody had chosen a version."""
        return Line(self.versions, tuple(w for w in self.words if w.word not in CHOOSE))

    def names(self, listed: Listed | None) -> dict[str, bool]:
        """What T3 lists, and whether it calls it old. If its list cannot be read, the last
        one that could be read counts."""
        if listed is not None:
            return {m.key: m.legacy for m in listed.models}
        rows = self.versions.items()
        return {m: v.offered == "old" for m, v in rows if v.offered != "no"}

    def answer(self, listed: Listed | None) -> Answer:
        """**The version that everybody gets.** The first of these that T3 lists: what a
        person chose, the newest that passed, the first of the untried, the newest that
        failed. What a person left is none of them."""
        names = self.names(listed)
        if self.choice and self.choice.model in names:
            return Answer(self.choice.model, "chosen")
        known = {
            m: self.versions.get(m, Version()) for m in names if m not in self.left
        }
        sound = {m: v for m, v in known.items() if not v.failed}
        if passed := newest_of(m for m, v in sound.items() if v.passed):
            return Answer(passed, "passed")
        if sound:
            order = {m: (v.place or sys.maxsize, names[m]) for m, v in sound.items()}
            first = min(order.values())
            these = (m for m, place in order.items() if place == first)
            return Answer(newest_of(these), "untried")
        return Answer(newest_of(known), "failed" if known else "left")

    def tried(self, listed: Listed | None) -> list[str]:
        """What is on trial, the newest first, one of each number. That one gets the small
        work. A pin tries nothing newer while its version answers. While T3's list cannot be
        read, a trial goes on by the last one that could be."""
        model, why = self.answer(listed)
        pinned = why == "chosen" and self.choice and self.choice.word == "pin"
        if model is None or pinned:
            return []
        return one_of_each(
            m
            for m, old in self.names(listed).items()
            if (v := self.versions.get(m)) and not (v.passed or v.failed)
            if not old and m not in self.left and is_newer(m, model)
        )

    def refusal(
        self, listed: Listed | None, word: str, model: str, by: str
    ) -> str | None:
        """Why this word of this person cannot be, or None. Asked before a command is shown
        too, so that every one that is shown works."""
        choice, before = self.choice, self.left.get(model)
        names, known = self.names(listed), self.versions.get(model)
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
            return None if before or (known and known.failed) else "not_sent_back"
        # What was left and then chosen can be left again.
        chosen = choice and choice.model == model
        gone = before and before.by in (by, "owner") and not chosen
        if gone or not (known or model in names):
            return "never_here"
        alone = self.after(Word(0, model, word, by, "", ""), 0, listed).answer(listed)
        return None if alone.model else "nothing_left"

    def so_already(self, word: str, model: str, by: str, now: float) -> bool:
        """Whether that very word stands. If the version failed since, it is a new one: now
        the person knows."""
        choice, known = self.choice, self.versions.get(model)
        said = choice and (choice.word, choice.model, choice.by) == (word, model, by)
        unknown = known and known.failed and not self.knew(model, now)
        return bool(said and not unknown)

    def after(self, word: Word, last: float, listed: Listed | None) -> Line:
        """The line once this was said. Only `allow` changes what is known of a version: it
        begins anew, in its place among the untried too. A choice changes nothing, so a
        release leaves nothing of it behind. `last` is the end of its newest run: a clock that
        was put back must not bring back what is forgiven."""
        versions, known = dict(self.versions), self.versions.get(word.model)
        seen = offered(self.names(listed), word.model)
        if word.word == "allow":
            last_place = max((v.place for v in versions.values()), default=0)
            versions[word.model] = Version(
                offered=seen,
                place=last_place and last_place + 1,
                begun=word.at,
                forgiven=max(word.at, last),
            )
        elif word.word in CHOOSE and not known:
            versions[word.model] = Version(offered=seen, begun=word.at)
        return Line(versions, (*self.words, word))


def offered(names: Mapping[str, bool], model: str) -> str:
    """What a list says of a version, as its row has it."""
    return "no" if model not in names else "old" if names[model] else "yes"


def two_readings(key: Key, model: str, names: Mapping[str, bool]) -> bool:
    """A version that is called like its line, beside others. Nobody can tell which one a
    command means, and no other name of it does better."""
    return model == key[1] and model in names and len(names) > 1


# --- the record -----------------------------------------------------------------------


def store() -> Path:
    """In a folder of its own, so that a person can put it aside with everything beside it."""
    return paths.resolve().data / "model-versions/versions.sqlite3"


@dataclass(frozen=True)
class Record:
    lines: Mapping[Key, Line] = field(default_factory=dict[Key, Line])
    began: float = 0
    broken: str = ""  # why it cannot be read
    closed: bool = False  # it may well be whole, and it only cannot be opened
    unasked: str = ""  # why nobody can tell whether it should be read at all

    def line(self, key: Key) -> Line:
        return self.lines.get(key) or Line()

    def notes(self) -> list[str]:
        """What everybody has to know while it cannot be read."""
        if not self.broken:
            return [self.unasked] if self.unasked else []
        way = (
            "Look at the disk and at the rights of its folder"
            if self.closed
            else f"To begin anew, move this folder away: {store().parent}. What our runs show comes back by itself. What people decided is lost"
        )
        return [
            f"The record of the model versions {self.broken}: {store()}. Until that is settled each line gives "
            f"the newest version that T3 lists, also one that the owner left, and nothing new is tried. {way}."
        ]


def _why(exc: Exception) -> str:
    return getattr(exc, "sqlite_errorname", "") or type(exc).__name__


def _busy(exc: Exception) -> bool:
    return _why(exc).startswith(("SQLITE_BUSY", "SQLITE_LOCKED"))


def _all(db: sqlite3.Connection, table: str) -> tuple[int, list[Any]]:
    """How many columns a table has, and its rows."""
    found = db.execute(f"SELECT * FROM {table} ORDER BY 1")
    return len(found.description), found.fetchall()


def _read(db: sqlite3.Connection) -> Record:
    if (found := db.execute("PRAGMA quick_check(1)").fetchone()[0]) != "ok":
        # It is said in one line, and SQLite uses several.
        return Record(broken=f"is damaged ({' '.join(found.split())})")
    tables = {name: _all(db, name) for name in ("began", "versions", "words")}

    def fact(at: float | None, why: str, runs: str) -> Fact | None:
        if at is None:
            return None
        shown = json.loads(runs)
        if any([str(x) for x in proof] != proof for proof in shown):
            raise ValueError("a run without what it shows")
        return Fact(at, why, tuple((run, what) for run, what in shown))

    versions: dict[Key, dict[str, Version]] = {}
    words: dict[Key, list[Word]] = {}
    try:
        # SQLite leaves the rules of a table out for whoever may only read a file. So what
        # was read goes through the same tables once more.
        with closing(sqlite3.connect(":memory:")) as rules:
            rules.executescript(_SCHEMA)
            for name, (columns, rows) in tables.items():
                again = f"INSERT INTO {name} SELECT {_given(columns)} FROM json_each(?)"
                # harness: allow-loop-io three tables in memory, one statement for each
                rules.execute(again, (json.dumps(rows),))
        ((began,),) = tables["began"][1]
        for i, line, model, *row in tables["versions"][1]:
            offered, place, begun, forgiven, noted, *facts = row
            known = Version(offered, place, begun, forgiven, noted)
            known = replace(known, passed=fact(*facts[:3]), failed=fact(*facts[3:]))
            versions.setdefault((i, line), {})[model] = known
        for _, at, i, line, *row in tables["words"][1]:
            words.setdefault((i, line), []).append(Word(at, *row))
    except (ValueError, TypeError, sqlite3.Error) as exc:
        return Record(broken=f"is damaged ({exc})")
    keys = versions.keys() | words.keys()
    lines = {k: Line(versions.get(k, {}), tuple(words.get(k, ()))) for k in keys}
    return Record(lines, began)


def load(wait: float = 2) -> Record:
    """What everybody reads. One that is being written is no broken one."""
    if not switched_on():
        return Record(unasked=trouble())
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
        # An empty file too: a record is never put there before it is complete.
        if _why(exc).startswith(("SQLITE_CORRUPT", "SQLITE_NOTADB", "SQLITE_ERROR")):
            return Record(broken=f"is damaged ({_why(exc)})")
        return Record(broken=f"cannot be opened ({_why(exc)})", closed=True)


def may_write() -> bool:
    return files.may_write(store())


def _put(db: sqlite3.Connection, was: Record, then: Record) -> None:
    def flat(fact: Fact | None) -> tuple[float | None, str | None, str | None]:
        return (
            (fact.at, fact.why, json.dumps(fact.runs)) if fact else (None, None, None)
        )

    rows = [
        (*key, m, v.offered, v.place, v.begun, v.forgiven, v.noted)
        + (*flat(v.passed), *flat(v.failed))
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
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(_SCHEMA)
            db.execute("INSERT INTO began VALUES(?)", (now().timestamp(),))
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

    Nobody else can write until it is done, and it may read our runs: that waits for nobody.
    No list of T3 is read under this lock and nothing is synced."""
    if not switched_on():
        raise HarnessError("line_versions_off")
    if load(wait).broken:
        raise HarnessError("line_versions_unreadable")
    if not may_write():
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
            # What counts is what stands there.
            then = _read(db)
            db.execute("COMMIT")
            return then
    except (sqlite3.Error, OSError) as exc:
        what = "busy" if _busy(exc) else "not_written"
        raise HarnessError(f"line_versions_{what}") from None


def meant(record: Record, snapshot: Catalog, word: str, target: str) -> tuple[Key, str]:
    """The line and the version that a person names, or the refusal."""
    instance, _, asked = target.partition("/")
    line, name = snapshot.line_of(instance, asked), version_key(asked)
    key = (instance, line if (instance, line) in record.lines else model_line(name))
    listed, known = snapshot.listed(*key), record.lines.get(key)
    if not asked or not (known or (listed and listed.models)):
        raise HarnessError("line_versions_unknown_line")
    if word == "release":
        return key, known.choice.model if known and known.choice else name
    if two_readings(key, name, (known or Line()).names(listed)):
        raise HarnessError("line_versions_two_readings")
    return key, name
