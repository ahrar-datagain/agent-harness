"""The desk of a lead: one line for each unit that agents work on, and what cannot wait.

A message pushes every change into the lead's turn as text, and the next one makes it out of date. A line stands for the
unit instead. A newer state takes its place, and the lead reads what holds now, between two steps.

Three things do not wait, and no newer state takes them away: the lead's word is needed, the agent is stuck, or "don't",
because something the lead relies on is wrong or must not happen yet. They stay open until whoever said it takes it back or
the lead answers.

Each machine keeps what its own threads have said. The exchange of `neighbours` brings it to the others, and nobody writes
into the store of another one. Nothing here sends a message or stops anybody."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import time
import zlib
from collections import Counter
from collections.abc import Collection, Generator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from secrets import token_hex
from types import MappingProxyType
from typing import Any, Final, NamedTuple

from harness_core import migration_view, neighbours, t3_runs, threads
from harness_core.errors import HarnessError
from harness_core.neighbours import Row, since
from harness_core.threads import Address

WORD: Final = "word"
STUCK: Final = "stuck"
DONT: Final = "dont"
KINDS: Final = {
    WORD: "NEEDS YOUR WORD",
    STUCK: "IS STUCK",
    DONT: "SAYS DON'T",
}
STOPPED: Final = "stopped"
"""What nobody has said: the last turn of a thread has ended with an error."""
NOBODY: Final[Address] = ("", "")
"""Who leads a thread that a person has begun."""
QUIET_S: Final = 600
"""So often at most a turn hears of lines that can wait, and at its beginning."""
UNREAD_S: Final = 600
"""After so long whoever wrote a line hears that nobody has read it, if its lead rests."""
KEPT_S: Final = 14 * 86_400
OVER_S: Final = KEPT_S
"""So long the others hear of what is over: as long as `harness stats` counts back."""
PAST_S: Final = 90 * 86_400
"""So long a question can be open. Its answer is kept longer, or it would be open again."""
SOON_S: Final = 45 * 60
"""A message that the same sender follows up so soon was out of date for whoever read it."""
MOST: Final = 500
LETTERS: Final = 300
"""How long a line may be. What needs more goes into a file, and the line names it."""
SHORT: Final = 8
SHOWN: Final = 5
"""So many lines, and so many questions, at one step. The others come at the next one."""
NEAR_S: Final = 10
"""So far the clocks of two machines may lie apart after they were set by each other."""
GRACE_S: Final = 60
"""So long a question is left to the message that brings it. Then it is shown here, if none has come."""
_ID: Final = re.compile(r"[\w.:%@=+/-]{1,300}", re.ASCII)
WORKS: Final = frozenset(("preparing", "starting", "running", "waiting"))
"""How T3 calls a turn that runs."""

_DDL: Final = """
CREATE TABLE IF NOT EXISTS desk_lines(
  thread TEXT NOT NULL, unit TEXT NOT NULL, lead TEXT NOT NULL, ready INTEGER NOT NULL,
  text TEXT NOT NULL, unchecked TEXT NOT NULL, branch TEXT NOT NULL, tip TEXT NOT NULL, file TEXT NOT NULL,
  at REAL NOT NULL, PRIMARY KEY(thread, unit)
) STRICT, WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS desk_asks(
  id TEXT PRIMARY KEY, thread TEXT NOT NULL, unit TEXT NOT NULL, lead TEXT NOT NULL,
  kind TEXT NOT NULL, text TEXT NOT NULL, meanwhile TEXT NOT NULL, at REAL NOT NULL, over REAL NOT NULL DEFAULT 0
) STRICT, WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS desk_marks(
  what TEXT PRIMARY KEY, seen REAL NOT NULL, over REAL NOT NULL, said TEXT NOT NULL, first REAL NOT NULL, at REAL NOT NULL
) STRICT, WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS desk_told(
  thread TEXT NOT NULL, what TEXT NOT NULL, at REAL NOT NULL, PRIMARY KEY(thread, what)
) STRICT, WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS desk_heirs(old TEXT PRIMARY KEY, new TEXT NOT NULL, at REAL NOT NULL) STRICT, WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS desk_led(thread TEXT PRIMARY KEY, lead TEXT NOT NULL, at REAL NOT NULL) STRICT, WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS desk_began(thread TEXT PRIMARY KEY, at REAL NOT NULL) STRICT, WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS desk_past(
  at REAL NOT NULL, thread TEXT NOT NULL, unit TEXT NOT NULL, lead TEXT NOT NULL, kind TEXT NOT NULL
) STRICT;
"""
"""`desk_marks` is what a lead of this machine has done with a line or a question. `seen` and `over` are the time of the
state that was read or taken, by the clock of whoever wrote it, so a newer state counts as new. `first` is when it was read
first, by the clock here. Who has read it stands in a row of its own (`read_by`). `desk_heirs` is who leads now in the place of whom.
`desk_led` is who gave each thread its work, and nobody if a person did: once it has moved, T3 keeps nothing of it. `desk_began` is when a lead has read something of it for the first time. `desk_past` has every state
that was said, so that a thread finds its lead again."""

_THREADS: Final = "orchestration_v2_projection_threads"
_MESSAGES: Final = "orchestration_v2_projection_messages"
_RUNS: Final = "orchestration_v2_projection_runs"
_COLUMNS: Final[dict[str, Mapping[str, str]]] = {
    _THREADS: dict.fromkeys(("thread_id", "title", "payload_json"), "TEXT"),
    _MESSAGES: dict.fromkeys(
        ("thread_id", "role", "updated_at", "payload_json"), "TEXT"
    ),
    _RUNS: {
        **dict.fromkeys(("thread_id", "status", "payload_json"), "TEXT"),
        "ordinal": "INTEGER",
    },
}
_INDEXES: Final = {
    _MESSAGES + "_latest_user_idx": ("thread_id", "updated_at", "message_id"),
    _RUNS + "_thread_ordinal_idx": ("thread_id", "ordinal"),
}


def _json(row: str, *names: str) -> str:
    wanted = ", ".join(f"'$.{name}'" for name in names)
    return f"CASE WHEN json_valid({row}.payload_json) THEN json_extract({row}.payload_json, {wanted}) END"


# Who has launched a thread on the same machine stands nowhere but in its first message.
_ABOUT: Final = f"""
    SELECT t.thread_id, t.title, {
    _json(
        "t",
        "delegatedFrom.environmentId",
        "delegatedFrom.threadId",
        "lineage.parentThreadId",
        "lineage.relationshipToParent",
        "createdBy",
    )
}, (SELECT {
    _json(
        "m",
        "createdBy",
        "senderThreadId",
        "linkedSender.environmentId",
        "linkedSender.threadId",
    )
}
      FROM {_MESSAGES} m INDEXED BY {_MESSAGES}_latest_user_idx
     WHERE m.thread_id = t.thread_id AND m.role = 'user' ORDER BY m.updated_at LIMIT 1)
      FROM json_each(?) k CROSS JOIN {_THREADS} t ON t.thread_id = k.value
"""
# What agents have written to these threads since then, one row for each message.
_WROTE: Final = f"""
    SELECT m.thread_id, m.updated_at, coalesce({_json("m", "linkedSender.threadId")}, {_json("m", "senderThreadId")})
      FROM json_each(?1) k CROSS JOIN {_MESSAGES} m INDEXED BY {_MESSAGES}_latest_user_idx
     WHERE m.thread_id = k.value AND m.updated_at >= ?2 AND m.role = 'user' AND {_json("m", "createdBy")} = 'agent'
     ORDER BY m.updated_at
"""
_NAMES: Final = f"""
    SELECT t.thread_id, t.title FROM json_each(?) k CROSS JOIN {_THREADS} t ON t.thread_id = k.value
"""
_STATE: Final = f"""
    SELECT r.status FROM {_RUNS} r INDEXED BY {_RUNS}_thread_ordinal_idx
     WHERE r.thread_id = ? AND {threads.began("r")} ORDER BY r.ordinal DESC LIMIT 1
"""
_CAME: Final = f"""
    SELECT m.updated_at, {_json("m", "text")} FROM {_MESSAGES} m INDEXED BY {_MESSAGES}_latest_user_idx
     WHERE m.thread_id = ? AND m.role = 'user' AND m.updated_at >= ? ORDER BY m.updated_at DESC LIMIT 200
"""


class Line(NamedTuple):
    """What holds of a unit now. `at` is the time by the clock of whoever wrote it, and `when` by the clock here."""

    sender: Address
    unit: str
    lead: Address
    ready: bool
    text: str
    unchecked: str
    branch: str
    tip: str
    file: str
    at: float
    when: float

    @property
    def key(self) -> str:
        return key(self.sender[1], self.unit)

    @property
    def short(self) -> str:
        """What a message calls it, so that it is known which one has come."""
        return self.key[:SHORT]


class Ask(NamedTuple):
    """What cannot wait. `over` is when whoever said it took it back."""

    id: str
    sender: Address
    unit: str
    lead: Address
    kind: str
    text: str
    meanwhile: str
    at: float
    over: float
    when: float


class Mark(NamedTuple):
    seen: float
    over: float
    said: str
    first: float


_NONE: Final = Mark(0, 0, "", 0)


@dataclass
class World:
    """What all machines have said, as far as it is known here."""

    here: str
    at: float = 0
    lines: list[Line] = field(default_factory=list[Line])
    asks: list[Ask] = field(default_factory=list[Ask])
    marks: dict[str, Mark] = field(default_factory=dict[str, Mark])
    moved: dict[Address, Address] = field(default_factory=dict[Address, Address])
    states: dict[Address, str] = field(default_factory=dict[Address, str])
    # Of each machine why its list doesn't count right now. Empty if it does.
    machines: dict[str, str] = field(default_factory=dict[str, str])
    # When each list was up to date, and when a thread has left for another machine.
    listed: dict[str, float] = field(default_factory=dict[str, float])
    left: dict[Address, float] = field(default_factory=dict[Address, float])
    # Children of T3 that have done their task. A message to one starts a new task.
    done: set[Address] = field(default_factory=set[Address])
    # Who gave a thread its work. `NOBODY` if a person did. It isn't in here if that isn't known.
    led: dict[Address, Address] = field(default_factory=dict[Address, Address])
    # When that was noted.
    noted: dict[Address, float] = field(default_factory=dict[Address, float])
    # The same thread at another address. `moved` has whoever took over as well.
    moves: dict[Address, Address] = field(default_factory=dict[Address, Address])
    # Why nobody can say what the other machines have. Empty if everything was read.
    trouble: str = ""
    # In which repositories a thread works, by the name that they have on every machine.
    repos: dict[Address, Collection[str]] = field(
        default_factory=dict[Address, Collection[str]]
    )
    projects: dict[Address, str] = field(default_factory=dict[Address, str])
    # Who leads in the place of whom, and since when.
    heirs: list[tuple[float, Address, Address]] = field(
        default_factory=list[tuple[float, Address, Address]]
    )
    # When a thread of this machine last heard from another one.
    heard: dict[tuple[str, Address], float] = field(
        default_factory=dict[tuple[str, Address], float]
    )
    # What each machine says of its readings, and by how much its clock differs. `readings` knows what it means.
    readings: dict[str, tuple[float, Row]] = field(
        default_factory=dict[str, tuple[float, Row]]
    )

    # What `who_hears` puts together once for all its answers.
    known: Any = field(default=None, repr=False, compare=False)

    def now(self, address: Address) -> Address:
        """Where a thread is now, or who leads in its place."""
        return threads.follow(self.moved, address)

    def mark(self, what: str) -> Mark:
        return self.marks.get(what, _NONE)

    def open(self, ask: Ask) -> bool:
        return not ask.over and self.mark(ask.id).over < ask.at

    def said_by(self, mine: Address) -> tuple[list[Line], list[Ask]]:
        """What a thread has on the desks of others, also from before it moved."""
        lines = [line for line in self.lines if self.now(line.sender) == mine]
        newest = {line.unit: line for line in sorted(lines, key=lambda x: x.when)}
        asks = [ask for ask in self.asks if self.now(ask.sender) == mine]
        return [*newest.values()], [ask for ask in asks if not ask.over]

    def of(self, lead: Address) -> tuple[list[Line], list[Ask]]:
        """What lies on this desk: of each unit the newest state that nobody has taken, and what is open."""
        newest: dict[tuple[Address, str], Line] = {}
        for line in self.lines:
            if self.now(line.lead) == lead:
                name = self.now(line.sender), line.unit
                if name not in newest or newest[name].when < line.when:
                    newest[name] = line
        lines = [line for line in newest.values() if self.mark(line.key).over < line.at]
        asks = [
            ask for ask in self.asks if self.now(ask.lead) == lead and self.open(ask)
        ]
        lines.sort(key=lambda line: line.when)
        # What came at the same moment stands in the order of `KINDS`.
        kinds = [*KINDS]
        asks.sort(key=lambda ask: (ask.when, kinds.index(ask.kind)))
        return lines, asks


def _seconds(text: object) -> float:
    with suppress(TypeError, ValueError):
        return datetime.fromisoformat(str(text)).timestamp()
    return 0.0


def key(thread: str, unit: str) -> str:
    return hashlib.sha256(f"{thread}\n{unit}".encode()).hexdigest()[:16]


def read_by(one: Line | Ask, whom: Address) -> str:
    """The mark that this person has read it. What somebody else has read is still new to them."""
    name = one.key if isinstance(one, Line) else one.id
    return f"{name}.{key(*whom)[:SHORT]}"


class No(HarnessError):
    """A refusal with a sentence for whoever ran the command. A hook reads this file, and `work` takes long to load."""

    def __init__(self, code: str, said: str) -> None:
        super().__init__(code)
        self.said = said


# ---- The store ----------------------------------------------------------------------------------------------------------


def store(state: Path) -> Path:
    return state / "desk" / "desk.sqlite3"


@contextmanager
def writing(state: Path, wait: float = 5) -> Generator[sqlite3.Connection]:
    with migration_view.writing(state, store(state), wait, also=_DDL) as db:
        yield db


_LED: Final = "SELECT 1 FROM sqlite_master WHERE name = 'desk_led'"


def _own(state: Path, now: float) -> Row:
    """What the threads of this machine have said, and what its leads have done. What is old says nothing any more."""
    found: Row = {"lines": [], "asks": [], "marks": {}, "heirs": [], "led": {}}
    with migration_view.opened(store(state)) as db:
        if db is None:
            return found
        db.row_factory = sqlite3.Row
        ask = "SELECT * FROM desk_lines WHERE at > ?"
        found["lines"] = [dict(row) for row in db.execute(ask, (now - KEPT_S,))]
        ask = "SELECT * FROM desk_asks WHERE at > ?"
        found["asks"] = [dict(row) for row in db.execute(ask, (now - PAST_S,))]
        found["marks"] = {
            row["what"]: [row["seen"], row["over"], row["said"], row["first"]]
            for row in db.execute("SELECT * FROM desk_marks")
        }
        # A store from before has none yet.
        if db.execute(
            "SELECT 1 FROM sqlite_master WHERE name = 'desk_heirs'"
        ).fetchone():
            heirs = db.execute("SELECT old, new, at FROM desk_heirs")
            found["heirs"] = [[*row] for row in heirs]
        if db.execute(_LED).fetchone():
            led = db.execute("SELECT thread, lead, at FROM desk_led")
            found["led"] = {id_: [lead, when] for id_, lead, when in led}
    return found


def everywhere(
    state: Path,
    now: float,
    names: Collection[str] = (),
    left: Mapping[str, float] = MappingProxyType({}),
) -> Row:
    """For the other machines: what is open, and for some days what is over. And who gave these threads their work, and when
    those have `left` that are on another machine now."""
    said = _own(state, now)
    asks = [row for row in said["asks"] if not row["over"] or row["over"] > now - OVER_S]  # fmt: skip
    return {
        "lines": sorted(said["lines"], key=lambda row: -row["at"])[:MOST],
        "asks": sorted(asks, key=lambda row: -row["at"])[:MOST],
        "led": {id_: both for id_, both in said["led"].items() if id_ in names},
        "left": dict(left),
        # First those of questions, which are six letters. An answer that is missing elsewhere opens its question again.
        "marks": dict(
            sorted(
                said["marks"].items(),
                key=lambda one: (len(one[0].partition(".")[0]) != 6, -one[1][3]),
            )[: 4 * MOST]
        ),
        "heirs": sorted(said["heirs"], key=lambda row: -row[2])[:MOST],
    }


def _add(world: World, machine: str, said: Row, shift: float) -> None:
    def address(joined: str) -> Address:
        return neighbours.address(joined)

    for row in said.get("lines", ()):
        whose: Row = {"sender": (machine, row["thread"]), "when": row["at"] + shift}
        whose |= {"lead": address(row["lead"]), "ready": bool(row["ready"])}
        about = row | whose
        world.lines.append(Line(**{name: about[name] for name in Line._fields}))
    for row in said.get("asks", ()):
        whose = {"sender": (machine, row["thread"]), "when": row["at"] + shift}
        about = row | whose | {"lead": address(row["lead"])}
        world.asks.append(Ask(**{name: about[name] for name in Ask._fields}))
    for old, new, when in said.get("heirs", ()):
        world.heirs.append((when + shift, address(old), address(new)))
    for what, (seen, over, text, first) in said.get("marks", {}).items():
        last = world.mark(what)
        if (over, seen) > (last.over, last.seen):
            world.marks[what] = Mark(seen, over, text, first + shift)


def _part(found: World, machine: str, at: float, said: Row) -> None:
    for old, to in said["moved"].items():
        found.moved[machine, old] = neighbours.address(to)
    shift = at - said["made"]
    found.readings[machine] = shift, said.get("readings", {})
    for id_, row in said["threads"].items():
        found.states[machine, id_] = row["state"]
        found.repos[machine, id_] = row["repos"]
        found.projects[machine, id_] = row["project"]
        if row["finished"]:
            found.done.add((machine, id_))
    found.machines[machine] = said["trouble"]
    found.listed[machine] = at
    for old, (lead, when) in said.get("desk", {}).get("led", {}).items():
        found.led[machine, old] = neighbours.address(lead) if lead else NOBODY
        found.noted[machine, old] = when + shift
    for old, when in said.get("desk", {}).get("left", {}).items():
        found.left[machine, old] = when + shift
    if machine != found.here:
        _add(found, machine, said.get("desk", {}), shift)
        return
    for pair, when in said["heard"].items():
        to, _, sender = pair.partition("\t")
        found.heard[to, neighbours.address(sender)] = when


def _others(found: World, db: sqlite3.Connection | None) -> None:
    ask = "SELECT machine, at, said FROM parts WHERE name = 'threads'"
    # harness: allow-loop-io the one part of each machine, of which a person has a handful
    for machine, at, packed in db.execute(ask).fetchall() if db else ():
        # One that is damaged takes nothing from the others.
        try:
            _part(found, machine, at, json.loads(zlib.decompress(packed)))
        except _broken() as exc:
            found.trouble = _TROUBLE.format(type(exc).__name__)
            found.machines[machine] = f"what it said can't be read ({type(exc).__name__})"  # fmt: skip
    heard = db.execute("SELECT id, heard FROM machines").fetchall() if db else ()
    for machine, at in heard:
        if machine == found.here or machine not in found.machines:
            continue
        # As long as it says nothing new, its last list holds.
        found.listed[machine] = at
        if (silent := found.at - at) > neighbours.SILENT_S:
            found.machines[machine] = f"it was last heard {since(silent)} ago"


_TROUBLE: Final = "What agents on other machines have said can't be read here right now ({})."  # fmt: skip


def _broken() -> tuple[type[Exception], ...]:
    odd = ArithmeticError, AttributeError, LookupError, TypeError
    return *neighbours.broken(), zlib.error, *odd


def world(state: Path, here: str) -> World:
    """All of it. What other machines have said went through the door of the list when it came."""
    found = World(here, time.time())
    try:
        with neighbours.opened(state, 0.2) as db:
            _others(found, db)
    except _broken() as exc:
        found.trouble = _TROUBLE.format(type(exc).__name__)
    own = _own(state, found.at)
    _add(found, here, own, 0)
    for id_, (lead, when) in own["led"].items():
        found.led[here, id_] = neighbours.address(lead) if lead else NOBODY
        found.noted[here, id_] = when
    found.moves = {**found.moved}
    heirs: dict[Address, Address] = {}
    for _, old, new in sorted(found.heirs):
        # Whoever leads again is nobody's predecessor any more.
        heirs.pop(new, None)
        heirs[old] = new
    found.moved |= heirs
    return found


# ---- Who I am, and who my lead is ---------------------------------------------------------------------------------------


@contextmanager
def _t3() -> Generator[Any]:
    try:
        with t3_runs.table_reader(
            *(_COLUMNS, _INDEXES), functions=("coalesce", "json_extract", "json_valid")
        ) as db:
            yield db
    except sqlite3.Error, HarnessError:
        raise No("desk_t3_unreadable", "T3's store can't be read right now. Try again, or write to your lead with `t3_thread_send`.") from None  # fmt: skip


def me() -> Address:
    here, thread = threads.machine(), os.environ.get("T3CODE_THREAD_ID", "")
    if not here or not thread:
        raise No("desk_no_thread", "The desk belongs to threads of T3, and this is none.")  # fmt: skip
    return here, thread


def begun(names: Collection[str]) -> dict[str, tuple[str, Address | None]]:
    """What these threads of this machine are called, and who gave them their work. `NOBODY`, if a person did. None, if T3
    can't say it: of a thread that came from another machine it keeps nothing that was before."""
    here = threads.machine()
    found: dict[str, tuple[str, Address | None]] = {}
    with _t3() as db:
        rows = db.execute(_ABOUT, (json.dumps([*names]),)).fetchall()
    for name, title, about_, first in rows:
        lead: Address | None = None
        machine, thread, parent, relation, made = json.loads(about_ or "[null, null, null, null, null]")  # fmt: skip
        by, local, there, linked = json.loads(first or "[null, null, null, null]")
        if machine and thread:
            lead = machine, thread
        elif parent and relation == "subagent":
            lead = here, parent
        elif name.startswith(CAME):
            # Its first message is the first one here, from whomever.
            pass
        elif by == "agent" and (sender := linked or local):
            lead = str(there or here), str(sender)
        elif by == "user" and made != "agent":
            lead = NOBODY
        found[name] = threads.one_line(title, 160), lead
    return found


CAME: Final = "thread:import:"
"""So T3 calls a thread that has come from another machine."""


def remember(state: Path, names: Collection[str], now: float) -> bool:
    """Note who gave these threads of this machine their work, as long as T3 can say it, and who did so for those. True if
    there was anything new."""
    with migration_view.opened(store(state)) as db:
        ask = "SELECT thread FROM desk_led"
        there = db is not None and db.execute(_LED).fetchone()
        known = {row[0] for row in db.execute(ask)} if db and there else set[str]()
    here, leads, new = threads.machine(), dict[str, Address](), {*names} - known
    # harness: allow-loop-io one question for each step up, of which there are two or three
    while new:
        found = {name: lead for name, (_, lead) in begun(new).items() if lead}
        known |= new
        leads |= found
        new = {thread for machine, thread in found.values() if machine == here} - known
    if leads:
        with writing(state) as db:
            rows = [(name, "\t".join(x) if x != NOBODY else "", now) for name, x in leads.items()]  # fmt: skip
            db.executemany("INSERT OR IGNORE INTO desk_led VALUES(?, ?, ?)", rows)
            # A thread may be open for months. What is older than any of them says nothing any more.
            db.execute("DELETE FROM desk_led WHERE at < ?", (now - 4 * PAST_S,))
    return bool(leads)


def above(state: Path, here: str, names: Collection[str]) -> set[str]:
    """These threads of this machine, and all others of it that are above somebody, also if they are settled by now."""
    found = world(state, here)
    todo = [(here, name) for name in names]
    todo += [lead for who, lead in found.led.items() if who[0] != here]
    todo += [one.lead for one in (*found.lines, *found.asks)]
    todo += [who for _, old, new in found.heirs for who in (old, new)]
    seen: set[Address] = set()
    while todo:
        if (who := todo.pop()) not in seen:
            seen.add(who)
            todo += [found.led[who]] if who in found.led else []
    return {name for machine, name in seen if machine == here}


def about(mine: Address) -> tuple[str, Address | None]:
    """What this thread is called, and who gave it its work. Nobody, if a person has begun it."""
    title, lead = begun([mine[1]]).get(mine[1], ("", None))
    return title, lead if lead != NOBODY else None


def state_of(world_: World, who: Address) -> str:
    """How T3 calls the last turn of a thread. On this machine as it is now, elsewhere as of the last exchange."""
    if who[0] == world_.here:
        with suppress(HarnessError), _t3() as db:
            row = db.execute(_STATE, (who[1],)).fetchone()
            return str(row[0]) if row else ""
    return world_.states.get(who, "")


def unit_of(title: str) -> str:
    """The name in front of a title, as people call the unit: ``COMBINED CHECK, no command loses …`` is COMBINED CHECK."""
    short = title.split(" · ")[0].split(", ")[0].split(": ")[0].strip()
    return threads.one_line(short, 60)


# ---- What agents say ----------------------------------------------------------------------------------------------------


def clean(text: str, what: str, most: int = LETTERS) -> str:
    """One line that may go to all machines."""
    from harness_core import credential_text

    said = threads.one_line(text, most + 1)
    if not said:
        raise No("desk_empty", f"Say {what} in a few words.")
    if len(said) > most:
        raise No("desk_too_long", f"Keep {what} to {most} letters. What needs more goes into a file: --file PATH.")  # fmt: skip
    # Only what clearly is one. "A wrong password is refused" is an ordinary sentence here.
    if any(found.sure for found in credential_text.find(said)):
        raise No("desk_secret", f"This looks like a password or a key, in {what}. It goes to other machines, so leave it out.")  # fmt: skip
    return said


def address(machine: str, thread: str) -> Address:
    """One that somebody has typed. A space or a new line often comes along with it."""
    found = machine.strip(), thread.strip()
    if not all(map(_ID.fullmatch, found)):
        raise No("desk_no_such_thread", f"{threads.one_line(' '.join(found), 120)} is no thread: name it with its ID, as in the address of a message.")  # fmt: skip
    return found


def spread(state: Path, now: float) -> None:
    """The other machines are to know it soon."""
    with suppress(*neighbours.broken()):
        if neighbours.wants(state, str(Path.home()), now):
            neighbours.begin()


def say(
    state: Path,
    mine: Address,
    lead: Address,
    unit: str,
    now: float,
    *,
    text: str = "",
    ready: bool = False,
    unchecked: str = "",
    branch: str = "",
    tip: str = "",
    file: str = "",
    asks: Mapping[str, tuple[str, str]] | None = None,
) -> list[str]:
    """Put the state of a unit in the place of the last one, and add what cannot wait. Returns the IDs of that.

    What is open from before stays open. A newer state says nothing about it."""
    thread, to = mine[1], "\t".join(lead)
    ids: list[str] = []
    with writing(state) as db:
        if text:
            db.execute(
                "INSERT OR REPLACE INTO desk_lines VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    thread,
                    unit,
                    to,
                    int(ready),
                    text,
                    unchecked,
                    branch,
                    tip,
                    file,
                    now,
                ),  # fmt: skip
            )
        for kind, (what, meanwhile) in (asks or {}).items():
            ids.append(id_ := token_hex(3))
            # harness: allow-loop-io three kinds at most, in one transaction
            db.execute(
                "INSERT INTO desk_asks VALUES(?, ?, ?, ?, ?, ?, ?, ?, 0)",
                (id_, thread, unit, to, kind, what, meanwhile, now),
            )
        kinds = [*(["ready" if ready else "report"] if text else []), *(asks or {})]
        db.executemany(
            "INSERT INTO desk_past VALUES(?, ?, ?, ?, ?)",
            [(now, thread, unit, to, kind) for kind in kinds],
        )
        db.execute("DELETE FROM desk_past WHERE at < ?", (now - 3 * KEPT_S,))
        db.execute("DELETE FROM desk_lines WHERE at < ?", (now - KEPT_S,))
        db.execute("DELETE FROM desk_asks WHERE at < ?", (now - PAST_S,))
    return ids


def renew(state: Path, thread: str, unit: str, tip: str, now: float) -> None:
    """Something is new about this line, so whoever has read it reads it once more. A line about another commit is not meant."""
    with writing(state) as db:
        ask = "UPDATE desk_lines SET at = ? WHERE thread = ? AND unit = ? AND tip = ? AND ready"
        db.execute(ask, (now, thread, unit, tip))


def close(state: Path, world_: World, mine: Address, id_: str, now: float) -> None:
    """Whoever has said it takes it back: it is answered, or it no longer holds."""
    _, asks = world_.said_by(mine)
    found = next((ask for ask in asks if ask.id == id_ and world_.open(ask)), None)
    if not found:
        raise No(
            "desk_not_yours",
            f"Nothing open of yours is called {id_}. `harness desk` shows what is.",
        )
    if found.sender != mine:
        # It was said before this thread moved, and nobody writes into the store of another machine.
        _set(state, [(id_, found.at, found.at, "", now)])
        # Nobody has answered it, so nobody is told that.
        tell(state, mine[1], [f"answered:{id_}"], now)
        return
    with writing(state) as db:
        db.execute("UPDATE desk_asks SET over = ? WHERE id = ?", (now, id_))


# ---- What the lead does -------------------------------------------------------------------------------------------------


def _set(state: Path, rows: Collection[tuple[str, float, float, str, float]]) -> None:
    """Note what was read or taken. What was read once keeps the time of the first time."""
    if rows:
        with writing(state) as db:
            db.executemany(
                """INSERT INTO desk_marks VALUES(?1, ?2, ?3, ?4, ?5, ?5) ON CONFLICT(what) DO UPDATE SET
                   first = CASE WHEN seen < ?2 THEN ?5 ELSE first END,
                   said = CASE WHEN ?3 > 0 THEN ?4 ELSE said END,
                   seen = max(seen, ?2), over = max(over, ?3), at = ?5""",
                rows,
            )
            old = max(row[4] for row in rows) - PAST_S - OVER_S
            db.execute("DELETE FROM desk_marks WHERE at < ?", (old,))


def note(state: Path, names: Collection[str], now: float) -> None:
    """A mark of whoever wants to know on all machines that something has been done."""
    _set(state, [(name, now, 0.0, "", now) for name in names])


def answer(state: Path, world_: World, lead: Address, id_: str, text: str, now: float) -> Ask:  # fmt: skip
    found = next((ask for ask in world_.of(lead)[1] if ask.id == id_), None)
    if not found:
        raise No("desk_not_open", f"Nothing on your desk that is open is called {id_}. `harness desk` shows what is.")  # fmt: skip
    _set(state, [(id_, found.at, found.at, text, now)])
    return found


def take(state: Path, world_: World, lead: Address, names: Collection[str], now: float) -> list[Line]:  # fmt: skip
    """These lines are dealt with. The next state of the unit comes back by itself."""
    lines, _ = world_.of(lead)
    found = [line for line in lines if line.unit in names or line.key in names]
    if lost := set(names) - {line.unit for line in found} - {x.key for x in found}:
        raise No("desk_no_line", f"No line on your desk is called {', '.join(sorted(lost))}. `harness desk` shows them.")  # fmt: skip
    _set(state, [(line.key, line.at, line.at, "", now) for line in found])
    return found


def seen(
    state: Path,
    lead: Address,
    lines: Collection[Line],
    asks: Collection[Ask],
    now: float,
) -> None:
    """Somebody has read these. Whoever says it leaves out what was read before."""
    rows = [(one.key, one.at, 0.0, "", now) for one in lines]
    rows += [(one.id, one.at, 0.0, "", now) for one in asks]
    rows += [(read_by(one, lead), one.at, 0.0, "", now) for one in (*lines, *asks)]
    if rows:
        _set(state, rows)
        with writing(state) as db:
            db.execute("INSERT OR IGNORE INTO desk_began VALUES(?, ?)", (lead[1], now))
        spread(state, now)


def take_over(state: Path, world_: World, mine: Address, old: Address, now: float) -> None:  # fmt: skip
    """From now on this thread leads in the place of another one. All that lies on its desk is here then, and what agents
    say to it comes here."""
    if (old := world_.now(old)) == mine:
        raise No("desk_yours", "That is your own desk already.")
    known = old in world_.states or any(world_.of(old))
    if not known and not (old[0] == mine[0] and about(old)[0]):
        raise No("desk_no_such_thread", f"No thread {old[1]} is known here. Check its ID, and name its machine with --at.")  # fmt: skip
    with writing(state) as db:
        db.execute(
            "INSERT OR REPLACE INTO desk_heirs VALUES(?, ?, ?)",
            ("\t".join(old), "\t".join(mine), now),
        )
        # Whoever leads again can be told anew that somebody else does.
        db.execute("DELETE FROM desk_told WHERE thread = ? AND what LIKE 'heir:%'", (mine[1],))  # fmt: skip


# ---- What is shown ------------------------------------------------------------------------------------------------------


def shown(line: Line, now: float, note: str = "") -> str:
    """`note` is what became of the commit since."""
    where = "".join(f" · {x}" for x in [f"{line.branch} {line.tip[:12]}".strip()] if x)
    left = f" · not checked: {line.unchecked}" if line.unchecked else ""
    file = f" · more: {line.file}" if line.file else ""
    word = "ready" if line.ready else "report"
    read = f" · {note}" if note else ""
    return f"{word} · {line.unit}{where}{read} · {since(now - line.when)} ago · {line.text}{left}{file}"


def asked(ask: Ask, now: float, *, answers: bool = True) -> str:
    until = f" · until then: {ask.meanwhile}" if ask.meanwhile else ""
    way = f' -> `harness desk answer {ask.id} "..."`' if answers else ""
    return f"{ask.unit} {KINDS[ask.kind]}, {since(now - ask.when)} ago: {ask.text}{until}{way}"


def message(world_: World, to: Address, text: str) -> str:
    """The call that brings a line to a thread. ``auto`` also wakes one that rests, which ``steer`` refuses."""
    there = f'environmentId="{to[0]}", ' if to[0] != world_.here else ""
    return f'`t3_thread_send({there}threadId="{to[1]}", mode="auto", message={json.dumps(text, ensure_ascii=False)})`'


def lead_of(state: Path, world_: World, mine: Address) -> tuple[str, Address | None]:
    """What a thread of this machine is called, and who its lead is: whom it has written to last, or who began it."""
    title, lead = about(mine)
    lead = last_lead(state, mine[1]) or lead
    if not lead:
        # T3 forgets who gave a thread its work when it moves. What the thread has said before still names them.
        lines, asks = world_.said_by(mine)
        lead = max(((x.when, x.lead) for x in (*lines, *asks)), default=(0, None))[1]
    return title, lead


def _above(state: Path, world_: World, thread: str) -> set[Address] | None:
    """This thread, and whoever has given it its work, up to the first that a person has begun. None, if T3 can't say it."""
    found, who = set[Address](), (world_.here, thread)
    try:
        # harness: allow-loop-io a few steps up, and only on this machine
        while thread and (who := world_.now(who)) not in found:
            found.add(who)
            if who[0] != world_.here or not (up := lead_of(state, world_, who)[1]):
                break
            who = up
    except No:
        return None
    return found


def _works_in(root: Path) -> set[str]:
    """The repositories of a folder, by the name that they have on every machine."""
    from harness_core import own_changes

    found = set[str]()
    # One that can't be read stops whoever lands in it all by itself.
    with suppress(HarnessError, OSError):
        for repo, _ in own_changes.around(root):
            found.add(own_changes.identity(repo))
    return found - {""}


def donts(state: Path, thread: str, root: Path | None = None) -> list[str]:
    """What somebody has asked not to do yet, or not to rely on. For whoever is about to land or to release.

    It counts whoever asks: what lies on the desk of this thread or of a lead above it, and what was said by anybody who
    works in the repositories of this folder. So a person at a shell hears it too, and whoever puts versions together.
    It never stops them, and it is never silent about something that it could not read."""
    if not (here := threads.machine()):
        return []
    now = time.time()
    try:
        found = world(state, here)
    except _broken() as exc:
        return [
            f"Whether somebody has said a don't can't be read right now ({type(exc).__name__}): see `harness desk`."
        ]
    said = [ask for ask in found.asks if ask.kind == DONT and found.open(ask)]
    if said:
        desks, repos = _above(state, found, thread), _works_in(root or Path.cwd())
        said = [
            ask
            for ask in said
            # Rather one too many than one that is missing without a word.
            if desks is None
            or found.now(ask.lead) in desks
            or repos & {*found.repos.get(found.now(ask.sender), ())}
        ]
    told = [
        f"{ask.unit} says since {since(now - ask.when)}: {ask.text} (`harness desk`, {ask.id})"
        for ask in said
    ]
    return told + ([found.trouble] if found.trouble else [])


HEAD: Final = (
    "On your desk, from agents and not from your user (`harness desk` has all of it):"
)


def _fits(texts: Collection[tuple[str, str]], room: int) -> tuple[list[str], set[str]]:
    """As many texts from the front as there is room for, and whose they are."""
    out: list[str] = []
    names: set[str] = set()
    for name, text in texts:
        if len(text) >= room:
            break
        room -= len(text) + 1
        out.append(text)
        names.add(name)
    return out, names


def _came(thread: str, wanted: Mapping[str, float]) -> set[str]:
    """Which of these a message to this thread has named since it was said. Any other message says nothing about them."""
    if not wanted:
        return set()
    begin = datetime.fromtimestamp(min(wanted.values()) - NEAR_S, UTC).isoformat()[:19]
    try:
        with _t3() as db:
            rows = db.execute(_CAME, (thread, begin)).fetchall()
    except HarnessError:
        # Then it is shown here, and at worst twice.
        return set()
    return {
        name
        for at, text in rows
        for name, when in wanted.items()
        if name in str(text or "") and _seconds(at) >= when - NEAR_S
    }


def _notes(state: Path, found: World, lines: Collection[Line], now: float) -> dict[str, str]:  # fmt: skip
    """Whether a reader has had what is ready. Most desks have nothing to ask, and a hook reads this file."""
    if not any(line.ready and line.tip for line in lines):
        return {}
    from harness_core import readings

    return readings.on_desk(state, found, lines, now)


def _for_lead(
    state: Path, found: World, lead: Address, now: float, begins: bool, room: int
) -> list[str]:
    """New questions at the next step. New lines at the beginning of a turn, and then every ten minutes at most."""
    lines, asks = found.of(lead)
    unread = [ask for ask in asks if found.mark(ask.id).seen < ask.at]
    fresh = [line for line in lines if found.mark(line.key).seen < line.at]
    # Whoever says something that cannot wait also sends it as a message. Then it is read already.
    named = _came(lead[1], {**{x.id: x.when for x in unread}, **{x.short: x.when for x in fresh}})  # fmt: skip
    came = [ask for ask in unread if ask.id in named]
    told = [line for line in fresh if line.short in named]
    seen(state, lead, told, came, now)
    late = [ask for ask in unread if ask not in came and now - ask.when >= GRACE_S]
    fresh = [line for line in fresh if line not in told]
    if fresh and not begins:
        with migration_view.opened(store(state)) as db:
            ask = "SELECT max(at) FROM desk_told WHERE thread = ? AND what = 'quiet'"
            last = db.execute(ask, (lead[1],)).fetchone()[0] if db else None
        if last and 0 <= now - last < QUIET_S:
            # What is ready does not wait: the lead may end the turn before the next break.
            fresh = [line for line in fresh if line.ready]
    # Those that are ready first. Of the others the newest say the most.
    fresh.sort(key=lambda line: (not line.ready, -line.when))
    texts = [(ask.id, asked(ask, now)) for ask in late[:SHOWN]]
    notes = _notes(state, found, fresh[:SHOWN], now)
    texts += [(x.key, shown(x, now, notes.get(x.key, ""))) for x in fresh[:SHOWN]]
    out, names = _fits(texts, room - len(HEAD) - 80)
    if not out:
        return []
    first = [line for line in fresh if line.key in names]
    new = [ask for ask in late if ask.id in names]
    if more := len(fresh) - len(first):
        out.append(f"{more} more line{'s' if more > 1 else ''}: `harness desk`.")
    if more := len(asks) - len(new):
        out.append(f"Also open: {more}.")
    seen(state, lead, first, new, now)
    if first:
        tell(state, lead[1], ["quiet"], now)
    return [HEAD, *out]


def tell(state: Path, thread: str, what: Collection[str], now: float, over: str = "") -> None:  # fmt: skip
    """Note that a thread has been told this, and that `over` no longer holds."""
    with writing(state) as db:
        db.execute(
            "DELETE FROM desk_told WHERE thread = ? AND what = ?", (thread, over)
        )
        db.executemany(
            "INSERT OR REPLACE INTO desk_told VALUES(?, ?, ?)",
            [(thread, one, now) for one in what],
        )
        db.execute("DELETE FROM desk_told WHERE at < ?", (now - PAST_S - KEPT_S,))


def _for_sender(
    state: Path, world_: World, mine: Address, now: float, room: int
) -> list[str]:
    """What became of my questions, each once. And a line that nobody has read, if the lead rests."""
    lines, asks = world_.said_by(mine)
    if not asks and not lines:
        return []
    with migration_view.opened(store(state)) as db:
        ask = "SELECT what FROM desk_told WHERE thread = ?"
        told = {row[0] for row in db.execute(ask, (mine[1],))} if db else set[str]()
    texts: list[tuple[str, str]] = []
    for one in asks:
        mark = world_.mark(one.id)
        wrote = world_.heard.get((mine[1], world_.now(one.lead)), 0) > one.when
        if mark.over >= one.at:
            said = f'Your lead has answered "{one.text}": {mark.said or "settled"}'
            texts.append((f"answered:{one.id}", said))
        elif wrote:
            said = f'Your lead has written to you since you said "{one.text}". If that settles it: `harness desk close {one.id}`.'
            texts.append((f"wrote:{one.id}", said))
    for line in lines:
        lead, waits = world_.now(line.lead), now - line.when
        unread = waits > UNREAD_S and world_.mark(line.key).seen < line.at
        if unread and line.ready and line.tip:
            from harness_core import readings

            # The lead hears of it once it is read, or gets no further.
            unread = not readings.not_yet(state, world_, line.tip, now)
        if unread and (how := state_of(world_, lead)) not in WORKS:
            rests = "your lead rests" if how else "it isn't known here whether your lead rests"  # fmt: skip
            call = message(world_, lead, brings(line.unit, line.ready, line.text, line.short))  # fmt: skip
            said = f"Nobody has read your line on {line.unit} for {since(waits)}, and {rests}. This wakes them: {call}"
            texts.append((f"unread:{line.key}:{line.at}", said))
    out, names = _fits([one for one in texts if one[0] not in told], room)
    if names:
        tell(state, mine[1], names, now)
    return out


def brings(unit: str, ready: bool, text: str, short: str) -> str:
    """The message that says the same as a line."""
    return f"For your desk: {unit}, {'ready' if ready else 'report'}. {text} (harness desk, {short})"


def last_lead(state: Path, thread: str) -> Address | None:
    """Whom this thread has written to last. So whoever named a lead once need not do it again."""
    with migration_view.opened(store(state)) as db:
        ask = "SELECT lead FROM desk_past WHERE thread = ? ORDER BY at DESC LIMIT 1"
        row = db.execute(ask, (thread,)).fetchone() if db else None
    return neighbours.address(row[0]) if row else None


def heir_of(mine: Address, heir: Address) -> str:
    other = f" --at {heir[0]}" if heir[0] != mine[0] else ""
    return f"Thread {heir[1]} leads in your place now. To lead again yourself: `harness desk take-over {heir[1]}{other}`."


def _led(state: Path, mine: Address, heir: Address, now: float, room: int) -> str:
    """Whoever has led until now hears it once. It may have been a mistake."""
    said, name = heir_of(mine, heir), f"heir:{heir[1]}"
    with migration_view.opened(store(state)) as db:
        ask = "SELECT 1 FROM desk_told WHERE thread = ? AND what = ?"
        if len(said) >= room or (db and db.execute(ask, (mine[1], name)).fetchone()):
            return ""
    tell(state, mine[1], [name], now)
    return said


def between(state: Path, thread: str, now: float, begins: bool, room: int) -> str:
    """What a thread reads between two steps, as a lead and as somebody who has one."""
    if not (here := threads.machine()):
        return ""
    found, mine = world(state, here), (here, thread)
    if (heir := found.now(mine)) != mine:
        return _led(state, mine, heir, now, room)
    out = _for_lead(state, found, mine, now, begins, room)
    left = room - sum(len(text) + 1 for text in out)
    out += _for_sender(state, found, mine, now, left)
    return "\n".join(out)


# ---- Whether it helps ---------------------------------------------------------------------------------------------------


def _rate(wrote: Collection[tuple[float, str]]) -> Row:
    """How many messages came in an hour in which any came, and how many were out of date soon after."""
    rows = sorted(wrote)
    last: dict[str, float] = {}
    late = 0
    for at, sender in rows:
        late += at - last.get(sender, 0) <= SOON_S
        last[sender] = at
    hours = len({int(at // 3600) for at, _ in rows})
    return {
        "messages": len(rows),
        "an_hour": round(len(rows) / hours, 1) if hours else 0.0,
        "out_of_date": round(100 * late / len(rows)) if rows else 0,
    }


def counts(state: Path, days: int, now: float) -> list[Row]:
    """For each lead of this machine that has a desk: what interrupted them before the first line lay there, and since.

    T3 keeps every message, so the time before can be counted too, by the same rule."""
    if not (here := threads.machine()):
        return []
    try:
        found = world(state, here)
        with migration_view.opened(store(state)) as db:
            if not db:
                return []
            began = dict(db.execute("SELECT thread, at FROM desk_began").fetchall())
            read = "SELECT what, first FROM desk_marks WHERE length(what) = 6 AND first >= ?"
            marks = db.execute(read, (now - days * 86_400,)).fetchall()
        begin = datetime.fromtimestamp(now - days * 86_400, UTC).isoformat()[:19]
        names = json.dumps([*began])
        with _t3() as db:
            rows = db.execute(_WROTE, (names, begin)).fetchall()
            titles = dict(db.execute(_NAMES, (names,)).fetchall())
    except _broken():
        return []
    begins = now - days * 86_400
    asks_ = {ask.id: ask for ask in found.asks if ask.when >= begins}
    whose = {id_: found.now(ask.lead)[1] for id_, ask in asks_.items()}
    out: list[Row] = []
    for thread, first in began.items():
        wrote = [(_seconds(at), str(by or "")) for to, at, by in rows if to == thread]
        waits = sorted(
            # Both by the clock here.
            max(0.0, read - asks_[id_].when)
            for id_, read in marks
            if whose.get(id_) == thread
        )
        lines, asks = found.of((here, thread))
        kinds = Counter(ask.kind for ask in asks_.values() if whose[ask.id] == thread)
        out.append(
            {
                "lead": unit_of(str(titles.get(thread) or thread)),
                "thread": thread,
                "since": first,
                "before": _rate([one for one in wrote if one[0] < first]),
                "after": _rate([one for one in wrote if one[0] >= first]),
                "lines": len(lines),
                "open": len(asks),
                "could_not_wait": dict(kinds),
                "read_after_s": {
                    "middle": round(waits[len(waits) // 2]) if waits else None,
                    "longest": round(waits[-1]) if waits else None,
                },
            }
        )
    return sorted(out, key=lambda row: -row["after"]["messages"])


def counted(rows: Collection[Row], now: float) -> list[str]:
    """The same in words."""

    def rate(row: Row) -> str:
        if not row["messages"]:
            return "none"
        return f"{row['an_hour']} an hour, {row['out_of_date']}% out of date within 45 min"  # fmt: skip

    out: list[str] = []
    for row in rows:
        kinds = ", ".join(f"{n} {kind}" for kind, n in row["could_not_wait"].items())
        waits = row["read_after_s"]
        read = f" Read after {waits['middle']} s in the middle, {waits['longest']} s at the longest." if waits["longest"] is not None else ""  # fmt: skip
        out += [
            f"Desk of {row['lead']}, since {since(now - row['since'])}",
            f"  Messages from agents before: {rate(row['before'])}",
            f"  Messages from agents since:  {rate(row['after'])}",
            f"  On it now: {row['lines']} lines, {row['open']} open. Could not wait in the last days: {kinds or 'nothing'}.{read}",
        ]
    return out
