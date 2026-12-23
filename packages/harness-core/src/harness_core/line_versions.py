"""Which version of a model line is in use on this machine, and every step that led there.

A step is one row: what happened, who did it and why, and the whole line as it is from then
on. Whoever asks takes the last row of the line and what T3 lists now, and nothing else. So
what is served is what was written.

T3 can stop listing the version in use. Then another one stands in until it is back. That
is worked out here for everybody who asks, and never written.

After each step SQLite makes a copy in another folder. Only `restore` reads it, when a person
says so. If the record cannot be read, a line gives the newest version that T3 lists, as
before there was a record, and everybody who asks is told so.
"""

import json
import os
import secrets
import sqlite3
from collections.abc import Callable, Collection, Iterable, Mapping
from contextlib import AbstractContextManager, closing, nullcontext
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, NamedTuple, cast

from harness_core import actor, files, host, paths
from harness_core.catalog import (
    Catalog,
    Listed,
    is_newer,
    model_line,
    newest_of,
    version_key,
)
from harness_core.errors import HarnessError

type Key = tuple[str, str]
type Step = dict[str, Any]
type Failed = Mapping[Key, Collection[str]]

# Whose word holds against whose. What somebody chose or sent back stays until somebody
# with as much to say changes it.
SAY: Final[Mapping[str, int]] = {"rule": 0, "lead": 1, "owner": 2}
PEOPLE: Final = ("lead", "owner")
MAX_REASON = 500
RECENT: Final = 7 * 86400  # how long a change is spoken of, in seconds
_TABLE: Final = """CREATE TABLE IF NOT EXISTS steps(n INTEGER PRIMARY KEY,at REAL NOT NULL,
  kind TEXT NOT NULL,instance TEXT NOT NULL,line TEXT NOT NULL,step TEXT NOT NULL,
  UNIQUE(instance,line,n)) STRICT"""
_ADD: Final = """INSERT INTO steps SELECT value->>'n',value->>'at',value->>'step',
  value->>'instance',value->>'line',value FROM json_each(?)"""
_LAST: Final = """SELECT step FROM steps
  WHERE n IN (SELECT max(n) FROM steps GROUP BY instance,line)"""
# What is said of a step later, so it has to be there. Asked by whoever reads and writes one.
_PASSED: Final = {
    "hours": 0.0,
    "finished_count": 0,
    "clean_count": 0,
    "returned_count": 0,
}
_FACTS: Final[Mapping[tuple[str, str], Mapping[str, Any]]] = {
    ("rule", "use"): _PASSED,
    ("rule", "ready"): _PASSED,
    ("rule", "back"): {"served": True, "rule": ""},
    ("lead", "back"): {"failed": []},
    ("owner", "back"): {"failed": []},
    ("lead", "noted"): {"noted": []},
}
# What somebody hears of, or has answered. The silent steps are many.
_SPOKEN: Final = """SELECT step FROM steps
  WHERE at>? AND kind NOT IN ('seen','worked') ORDER BY n"""


def switched_on() -> bool:
    """Whether this machine follows model versions at all. Not unless `host.toml` says so.

    Otherwise nothing is read, written or said, and a line gives what T3 lists as newest."""
    try:
        part = host.settings(paths.resolve()).get("model_versions")
    except HarnessError:
        return False
    return isinstance(part, dict) and cast(dict[str, object], part).get("on") is True


def now() -> datetime:
    return datetime.now(UTC)


# --- one line -------------------------------------------------------------------------


@dataclass(frozen=True)
class State:
    """A line as it is after its last step. This is what stands in the row."""

    in_use: str = ""  # nothing before the first look
    by: str = ""  # who put it there, from which thread, why, when, and in which step
    thread: str = ""
    reason: str = ""
    since: float = 0.0
    change: int = 0
    held: bool = False  # a person chose it, so the rule leaves it there
    pinned: bool = False  # and nothing newer is tried
    sent_back: Mapping[str, str] = field(default_factory=dict[str, str])  # and by whom
    # When a version was first seen here. What it did well counts from then on.
    seen: Mapping[str, float] = field(default_factory=dict[str, float])
    # When a person allowed it again. What it did badly counts from then on, else always.
    allowed: Mapping[str, float] = field(default_factory=dict[str, float])
    # A run that a version finished alone. So it is known to work here.
    worked: Mapping[str, str] = field(default_factory=dict[str, str])
    ready: str = ""  # this one passed, and it waits for a person

    @property
    def chosen(self) -> tuple[str, str, bool, bool]:
        return self.in_use, self.by, self.held, self.pinned

    def served(self, listed: Listed | None) -> str | None:
        """What everybody gets: the version in use, or the one that stands in for it.

        That is the newest older one that has worked here, else the one seen here first, so
        that it stays when another one appears. A version is seen once a session that may
        write has looked. Before that the newest one stands in, as before there was a record.
        """
        if self.in_use not in self.sent_back and (
            listed is None or self.in_use in listed
        ):
            return self.in_use or None
        if (model := self.older(listed, self.worked)) or listed is None:
            return model
        left = [m for m in self.seen if m in listed and m not in self.sent_back]
        first = min((self.seen[m] for m in left), default=0)
        return newest_of(m for m in left if self.seen[m] == first) or listed.fallback(
            self.sent_back
        )

    def older(self, listed: Listed | None, among: Collection[str]) -> str | None:
        """The newest one of these before the version in use."""
        return newest_of(
            m
            for m in among
            if (listed is None or m in listed)
            and m not in self.sent_back
            and is_newer(self.in_use, m)
        )

    def known(self, listed: Listed | None) -> set[str]:
        """Every version that could ever be served, whether T3 lists it now or not."""
        models = listed.models if listed else ()
        return {*self.seen, *self.worked, *(m.key for m in models)}

    def tried(self, listed: Listed | None) -> list[str]:
        """Every newer version on trial, the newest first. That one gets the small work."""
        if listed is None or self.pinned or not self.in_use:
            return []
        newer = listed.newer_than(self.in_use, self.sent_back)
        return [m for m in newer if m in self.seen]


def about(step: Step) -> str:
    """The version that a step is about."""
    return step["before" if step["step"] == "back" else "model"]


def after(was: State, step: Step) -> State:
    """The one place that says what a step does, one that is written and one that is planned."""
    kind, model, by, at = step["step"], step["model"], step["by"], step["at"]
    sent_back, worked = dict(was.sent_back), dict(was.worked)
    seen, allowed = dict(was.seen), dict(was.allowed)
    chosen = kind in ("start", "use", "pin")
    if kind == "allow" or (chosen and model in sent_back):
        # It begins anew, whatever it did before.
        sent_back.pop(model, None)
        worked.pop(model, None)
        seen[model] = allowed[model] = at
    elif chosen or kind == "seen":
        seen.setdefault(model, at)
    elif kind == "back":
        # With what a person passed over, because it plainly fails and no look had said so.
        over = dict.fromkeys(step["facts"].get("failed", ()), "rule")
        sent_back = over | sent_back | {step["before"]: by}
    elif kind == "worked":
        worked |= step["facts"]["worked"]
        worked = {m: run for m, run in worked.items() if run}
    elif kind == "release" and was.pinned:
        # What was listed beside a pin was not tried. Its day begins now.
        seen = {
            m: t for m, t in seen.items() if m == model or not is_newer(m, was.in_use)
        }
    new = replace(was, sent_back=sent_back, worked=worked, seen=seen, allowed=allowed)
    if chosen or (kind == "back" and step["before"] == was.in_use):
        new = replace(
            new,
            in_use=model,
            by=by,
            thread=step["thread"],
            reason=step["reason"],
            since=at,
            change=step["n"],
            held=chosen and by in PEOPLE,
            pinned=kind == "pin",
        )
    if kind == "release":
        new = replace(new, held=False, pinned=False)
    if kind == "ready":
        return replace(new, ready=model)
    over = kind in ("unready", "release", "pin") or about(step) == was.ready
    return replace(new, ready="") if over else new


def _may(by: str, was: State, new: State) -> bool:
    """Whether everything stays that somebody with more to say has said."""
    say = SAY[by]
    if was.held and SAY[was.by] > say and new.chosen != was.chosen:
        return False
    above = {m: who for m, who in was.sent_back.items() if SAY[who] > say}
    return above.items() <= new.sent_back.items()


# --- the record -----------------------------------------------------------------------


def store() -> Path:
    """In a folder of its own, so that a person can put it aside with everything beside it."""
    return paths.resolve().data / "model-versions/steps.sqlite3"


def copy() -> Path:
    return paths.resolve().state / "model-versions-copy.sqlite3"


@dataclass
class Record:
    """Every line as it is, and the steps of the last days that somebody hears of."""

    lines: dict[Key, State] = field(default_factory=dict[Key, State])
    steps: list[Step] = field(default_factory=list[Step])
    last: int = 0  # the number of the last step
    broken: str = ""  # why it cannot be read
    closed: bool = False  # it may well be whole, and it only cannot be opened
    # What plainly does not work here now. No row says that. A look at our runs does.
    failed: Failed = field(default_factory=dict[Key, Collection[str]])

    def plus(self, steps: Iterable[Step]) -> Record:
        """The record with these steps at its end, or the refusal."""
        lines, whole, last = dict(self.lines), list(self.steps), self.last
        for last, step in enumerate(steps, last + 1):
            key, step["n"] = (step["instance"], step["line"]), last
            was = lines.get(key) or State()
            lines[key] = after(was, step)
            if not _may(step["by"], was, lines[key]):
                raise HarnessError("line_versions_owner")
            whole.append(step | {"after": asdict(lines[key])})
        return replace(self, lines=lines, steps=whole, last=last)

    def notes(self) -> list[str]:
        """What everybody has to know while it cannot be read."""
        if not self.broken:
            return []
        if self.closed:
            way = "Look at the disk and at the rights of its folder"
        elif copy().exists():
            way = "To go on with the last copy: harness roster restore"
        else:
            way = f"There is no copy. To begin anew, move this folder away: {store().parent}"
        return [
            f"The record of the model versions in use {self.broken}: {store()}. Until that is settled each line gives "
            f"the newest version that T3 lists, also one that the owner sent back, and nothing new is tried. {way}."
        ]


def _why(exc: Exception) -> str:
    return (
        getattr(exc, "sqlite_errorname", "")
        or getattr(exc, "code", "")
        or type(exc).__name__
    )


def _busy(exc: Exception) -> bool:
    return _why(exc).startswith(("SQLITE_BUSY", "SQLITE_LOCKED"))


def _fits(found: Mapping[str, Any], like: Mapping[str, Any]) -> None:
    if any(type(found.get(name)) is not type(value) for name, value in like.items()):
        raise HarnessError("line_versions_wrong_step")


def _state(row: Step) -> State:
    """A row as the line after it, once everything is there that anybody reads from it.

    What a newer harness added is left out. What is missing or has another form is damage,
    and never nothing: a rejection that is gone would let the version back in."""
    _fits(row, _LIKE)
    _fits(row["facts"], _FACTS.get((row["by"], row["step"]), {}))
    blank = asdict(State())
    was = {name: row["after"][name] for name in blank}
    _fits(was, blank)
    for name, value in (("seen", 0.0), ("allowed", 0.0), ("worked", "")):
        _fits(was[name], dict.fromkeys(was[name], value))
    for who in was["sent_back"].values():
        SAY[who]
    return State(**was)


def _read(db: sqlite3.Connection) -> Record:
    begun = db.execute("SELECT 1 FROM sqlite_schema").fetchone()
    rows = db.execute(_LAST).fetchall() if begun else []
    if not rows:
        # Nobody has written a step yet. If there is a copy, somebody had.
        return Record(broken="is empty" if copy().exists() else "")
    spoken = db.execute(_SPOKEN, (now().timestamp() - RECENT,)).fetchall()
    try:
        last: list[Step] = [json.loads(text) for (text,) in rows]
        steps: list[Step] = [json.loads(text) for (text,) in spoken]
        lines = {(step["instance"], step["line"]): _state(step) for step in last}
        for step in steps:
            _state(step)
        return Record(lines, steps, max(step["n"] for step in last))
    except HarnessError, ValueError, TypeError, LookupError, AttributeError:
        return Record(broken="is damaged (a step has another form)")


def _load(path: Path, wait: float, *, whole: bool = False) -> Record:
    try:
        path.stat()
        with closing(files.open_sqlite(path, timeout=wait, isolation_level=None)) as db:
            db.execute("BEGIN")
            if whole and (found := _damage(db)):
                return Record(broken=f"is damaged ({found})")
            return _read(db)
    except FileNotFoundError:
        return Record(broken="is gone" if copy().exists() else "")
    except (sqlite3.Error, OSError) as exc:
        if _busy(exc):
            raise HarnessError("line_versions_busy") from None
        if _why(exc).startswith(("SQLITE_CORRUPT", "SQLITE_NOTADB", "SQLITE_ERROR")):
            return Record(broken=f"is damaged ({_why(exc)})")
        return Record(broken=f"cannot be opened ({_why(exc)})", closed=True)


def _damage(db: sqlite3.Connection) -> str:
    found = db.execute("PRAGMA quick_check(1)").fetchone()[0]
    return "" if found == "ok" else found


def load(wait: float = 2) -> Record:
    """What everybody reads. One that is being written is no broken one."""
    return _load(store(), wait) if switched_on() else Record()


class Taken(NamedTuple):
    """The steps that count now, the record after them, and what went wrong with the copy."""

    steps: list[Step]
    record: Record
    trouble: str = ""


def may_write() -> bool:
    return files.may_write(store())


def write(
    decide: Callable[[Record, Any], Iterable[Step]],
    *,
    wait: float = 2,
    runs: AbstractContextManager[Any] | None = None,
) -> Taken:
    """The only way to add steps. They are decided from what stands there now.

    **Whoever takes two locks takes them here and in this order: first the one of the record
    of our runs (`runs`), so that nobody corrects what a step rests on before it stands, then
    the one of this record.** T3's lists are read before both, and the copy comes after both.
    """
    if not switched_on():
        raise HarnessError("line_versions_off")
    if load(wait).broken:
        raise HarnessError("line_versions_unreadable")
    if not may_write():
        raise HarnessError("line_versions_readonly")
    with runs or nullcontext() as evidence:
        taken = _commit(lambda record: decide(record, evidence), wait)
    # Also if nothing is new: the copy of the step before may have failed.
    return taken._replace(trouble=_copied(wait) if taken.record.last else "")


def _commit(decide: Callable[[Record], Iterable[Step]], wait: float) -> Taken:
    try:
        files.ensure_private_dir(store().parent)
        os.close(files.open_private_append(store()))
        with closing(
            files.open_sqlite(store(), write=True, timeout=wait, isolation_level=None)
        ) as db:
            db.execute("PRAGMA journal_mode=WAL")
            # Begun before the last row is read, so that nothing comes between.
            db.execute("BEGIN IMMEDIATE")
            if (was := _read(db)).broken:
                raise HarnessError("line_versions_unreadable")
            then = was.plus(decide(was))
            if new := then.steps[len(was.steps) :]:
                for step in new:
                    _state(step)
                db.execute(_TABLE)
                db.execute(_ADD, (json.dumps(new),))
                db.execute("COMMIT")
    except (sqlite3.Error, OSError) as exc:
        what = "busy" if _busy(exc) else "not_written"
        raise HarnessError(f"line_versions_{what}") from None
    return Taken(new, then)


def _copied(wait: float) -> str:
    """Put a copy into the other folder. The step stands, whatever comes of it."""
    try:
        # It is read only when the one before is done. So no older copy replaces a later one.
        with _copying(wait), closing(files.open_sqlite(store(), timeout=wait)) as db:
            db.execute("BEGIN")
            if found := _damage(db):
                raise sqlite3.DatabaseError(found)
            # What SQLite would write to a disk, with all that stands in its log. Bytes 18
            # and 19 say that there is one, and the copy has none beside it.
            whole = db.serialize()
            files.atomic_write(copy(), whole[:18] + b"\1\1" + whole[20:])
    except (sqlite3.Error, OSError, HarnessError, AttributeError) as exc:
        # The last one: Python has `serialize` only if its SQLite was built with it.
        return f"The step counts. Its copy could not be written ({_why(exc)}): {copy()}. The next step tries again."
    return ""


def _copying(wait: float) -> AbstractContextManager[None]:
    """One session at a time makes or takes the copy. That is a lock of its own, so nobody who
    waits for one of the two records ever waits for a copy."""
    files.ensure_private_dir(copy().parent)
    return files.exclusive_lock(copy().with_suffix(".lock"), timeout_s=wait)


def restore() -> tuple[Record, str]:
    """Put the last copy in the place of a record that is damaged or gone. Nothing else does.

    It is looked at once more here, because what a person was told may be long ago. The copy
    is proven before anything moves, and what was there is kept beside it."""
    folder, kept = store().parent, ""
    with _copying(2):
        if not (was := load()).broken:
            raise HarnessError("line_versions_sound")
        if was.closed or not may_write():
            raise HarnessError("line_versions_closed")
        found = _load(copy(), 2, whole=True)
        if found.broken or not found.last:
            raise HarnessError("line_versions_no_copy")
        try:
            whole = copy().read_bytes()
            if folder.exists():
                kept = f"{folder}.broken-{now():%Y%m%dT%H%M%S%f}"
                folder.rename(kept)
            files.ensure_private_dir(folder)
            files.atomic_write(store(), whole)
        except OSError:
            raise HarnessError("line_versions_not_written") from None
    return found, kept


def row(
    key: Key,
    step: str,
    model: str,
    before: str | None,
    by: str,
    reason: str,
    facts: Mapping[str, object] | None = None,
) -> Step:
    return {
        "id": secrets.token_hex(4),  # what a person names. It is never given twice
        "at": now().timestamp(),
        "instance": key[0],
        "line": key[1],
        "step": step,
        "model": model,
        "before": before or "",
        "by": by,
        "thread": actor.current_actor().thread_id,
        "reason": reason,
        "facts": dict(facts or {}),
    }


_LIKE: Final = {"n": 0, **row(("", ""), "", "", "", "", "")}


# --- what a person decides ------------------------------------------------------------


def decided(
    record: Record, snapshot: Catalog, step: str, target: str, *, by: str, reason: str
) -> list[Step]:
    """The step that this decision makes, none if it is so already, or the refusal.

    Nothing is written. Whoever shows a command asks here first whether it works now."""
    if by not in PEOPLE:
        raise HarnessError("line_versions_by")
    if not reason.strip() or not reason.isprintable() or len(reason) > MAX_REASON:
        raise HarnessError("line_versions_reason")
    if record.broken:
        raise HarnessError("line_versions_unreadable")
    instance, _, asked = target.partition("/")
    line, name = snapshot.line_of(instance, asked), version_key(asked)
    key = (instance, line if (instance, line) in record.lines else model_line(name))
    # None if T3's list cannot be read now.
    listed = snapshot.listed(*key)
    if not asked or (key not in record.lines and not (listed and listed.models)):
        raise HarnessError("line_versions_unknown_line")
    alone = listed is None or len(listed.models) < 2 or name not in listed
    if step != "release" and name == key[1] and not alone:
        # A version that is called like its line. Nobody can tell which one is meant.
        raise HarnessError("line_versions_two_readings")
    state = record.lines.get(key) or State()
    served, refused = state.served(listed), state.sent_back.get(name)
    model, before, facts = name, "", dict[str, object]()
    if step in ("use", "pin"):
        if listed is None and name != served:
            raise HarnessError("line_versions_no_list")
        if listed is not None and name not in listed:
            raise HarnessError("line_versions_not_listed")
        if state.chosen == (name, by, True, step == "pin"):
            return []
        before = served
    elif step == "back":
        here = name in state.seen or (listed is not None and name in listed)
        if not here or refused in (by, "owner"):
            raise HarnessError("line_versions_never_here")
        model, before, bad = served, name, list[str]()
        if name == served:
            # Nobody lands on one that plainly failed and that no look has sent back yet.
            gone = {name: by, **state.sent_back}
            bad = sorted({*record.failed.get(key, ())} - {state.in_use, *gone})
            gone |= dict.fromkeys(bad, "rule")
            model = replace(state, sent_back=gone).served(listed)
        facts["failed"] = bad
        if model is None:
            missing = "no_list" if listed is None else "nothing_left"
            raise HarnessError(f"line_versions_{missing}")
    elif step == "release":
        if not state.held:
            raise HarnessError("line_versions_not_held")
        model = served or state.in_use
    elif step != "allow":
        raise HarnessError("line_versions_step")
    elif name not in {*state.sent_back, state.in_use, served}:
        raise HarnessError("line_versions_not_sent_back")
    return [row(key, step, model, before, by, reason, facts)]


def works(record: Record, snapshot: Catalog, step: str, target: str, by: str) -> bool:
    """Whether a command that is about to be shown would do something now."""
    try:
        steps = decided(record, snapshot, step, target, by=by, reason="shown")
        return record.plus(steps).last > record.last
    except HarnessError:
        return False


def act(
    snapshot: Catalog, step: str, target: str, *, by: str, reason: str, failed: Failed
) -> Taken:
    """What a person decided, with the reason in their words. Nothing if it is so already."""
    fresh = snapshot.again()

    def decide(now: Record, _: object) -> list[Step]:
        now.failed = failed
        return decided(now, fresh, step, target, by=by, reason=reason)

    return write(decide)
