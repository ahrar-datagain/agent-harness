"""The desk of a lead: one line for each unit that agents work on, and what cannot wait.

A message pushes every change into the lead's turn as text, and the next one makes it out of date. A line stands for the
unit instead. A newer state takes its place, and the lead reads what holds now, between two steps.

Three things do not wait, and no newer state takes them away: the lead's word is needed, the agent is stuck, or "don't",
because something the lead relies on is wrong or must not happen yet. They stay open until whoever said it takes it back or
the lead answers.

What an agent can't say itself is seen from outside: that it has stopped (`stopped`), or that it stands still (`_rests`).

Each machine keeps what its own threads have said. The exchange of `neighbours` brings it to the others, and nobody writes
into the store of another one. Nothing here sends a message or stops anybody."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
import time
import zlib
from collections import defaultdict
from collections.abc import Callable, Collection, Generator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import cache
from itertools import chain
from pathlib import Path
from secrets import token_hex
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final, NamedTuple, cast

from harness_core import migration_view, neighbours, said_once, t3_runs, threads
from harness_core.errors import HarnessError
from harness_core.neighbours import Row, since
from harness_core.threads import Address

if TYPE_CHECKING:
    from harness_core.who_hears import Hears

WORD: Final = "word"
STUCK: Final = "stuck"
DONT: Final = "dont"
PART: Final = "part"
PARTS: Final = {"machines": "machines, room, disks, commits, notes, hooks and the settings of T3"}  # fmt: skip
"""What of the harness itself can have a lead of its own. `take_over` keeps who that is, as if the part were a thread before
them. So it reaches every machine, and goes along with a move and a hand-over."""
ONCE: Final = "once"
NOTE: Final = " (note)"
"""What the name of a piece ends with where somebody was only told something about it, once. So the note and the state of the piece stand side
by side, and neither takes the place of the other."""
FOLLOW: Final = "follow"
"""A directed message stays with its addressee. An ordinary one follows the writer. Older messages have neither mark."""
LED: Final = "led:"
"""Both addresses in a single-thread assignment have this prefix. Older versions relay the row without treating either
address as a real desk, even if that lead later hands over a desk."""
HARNESS: Final[Address] = (PART, "b5d46474bfecf005c02371c2482df0486f8a4d52")
"""The harness is a project like any other: a part of that name for each of its repositories, by its first commit, because that is the
only name that every machine has for it."""
LEADS: Final = "harness desk take-over project"
"""With this whoever leads a whole project says so, once."""
_THREAD: Final = re.compile(r"(?:mcp|thread|node|import):|[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$")  # fmt: skip
"""How T3 numbers a thread. What a part of the harness says itself has the name of that part there (`who_hears.matter`)."""
OF_TICKETS: Final = ("ticket:", "start:")
"""How the sender of a matter about one ticket begins (`ticket_back`, `ticket_starts`). The program behind it reads the answer itself."""
LANDS: Final = "landing:"
"""The same of a piece that has its yes and can't go onto the main line (`landing`). It lies with its writer."""
NOTICED: Final = "harness:noticed:"
"""One writer per machine. A mark is keyed by sender and unit, without the machine. These reports expire with
the last complaint, however old the first telling is."""
KINDS: Final = {
    WORD: "NEEDS YOUR WORD",
    STUCK: "IS STUCK",
    DONT: "SAYS DON'T",
}
STOPPED: Final = "stopped"
"""What nobody has said: the last turn of a thread has ended with an error."""
LIMIT: Final = "limit"
"""The same, because its account has no room left."""
RESTS: Final = "rests"
"""It rests, nothing will wake it, and it hasn't answered its lead."""
WENT: Final = "went"
"""It had stopped because its account was empty, and has gone on by itself since. It is read once and wakes nobody."""
OUTSIDE: Final = {
    **{STOPPED: "IS STUCK", LIMIT: "IS STUCK", RESTS: "RESTS"},
    WENT: "HAS GONE ON",
}
"""What nobody has said and is seen from outside."""
NOBODY: Final[Address] = ("", "")
"""Who leads a thread that a person has begun."""
QUIET_S: Final = 600
"""So often at most a turn hears of lines that can wait, and at its beginning."""
STILL_S: Final = 3600
"""So often a lead hears at most, at the beginning of a turn, that something it has read is still open."""
UNREAD_S: Final = 600
"""After so long an unanswered urgent message can wake a resting lead through the desk."""
KEPT_S: Final = 14 * 86_400
LIVE: Final = "went live by itself"
LANDED: Final = "is on the main line"
BACK: Final = "was taken back"
"""What the mark of a hand-in says that nobody had to take off the desk: that it runs, that it doesn't run yet where the project says how to
see what does (`running`), and that it had come and is gone again."""
RUNS: Final = (LIVE, LANDED, BACK)
OVER_S: Final = KEPT_S
"""So long the others hear of what is over."""
PAST_S: Final = 90 * 86_400
"""So long a question can be open. Its answer is kept longer, or it would be open again."""
_EACH_S: Final = 2 * 86_400
"""So long it is known everywhere when a thread has reported, also if a later report has taken the place of that one."""
_ASKED_S, _APART_S = 86_400, 60
"""So long a question counts that has only come as a message, and by so much the clocks of two machines may differ."""
MOST: Final = 500
SENT: Final = 5000
"""So many lines go to the other machines, and as many questions. That is all of them: the busiest day so far had 182 lines, and fourteen such
days have 2,600."""
LETTERS: Final = 300
"""How long a line may be. What needs more goes into a file, and the line names it."""
SHORT: Final = 8
_KEY_SIZE: Final = 16
SHOWN: Final = 5
"""So many lines, and so many questions, at one step. The others come at the next one."""
NEAR_S: Final = 10
"""So far the clocks of two machines may lie apart after they were set by each other."""
HOOK_S: Final = 0.1
"""So long a hook waits for the store at most. No signal ends such a wait, and a hook that takes too long is ended with all that
others had to say in it."""
GRACE_S: Final = 60
"""So long a question is left to the message that brings it. Then it is shown here, if none has come."""
STOOD_S: Final = 300
"""Many go on by themselves after an error. So long nobody hears of it."""
REST_S: Final = 600
"""So long a thread may rest before its lead hears that it owes them an answer. In three days 28 of 75 went on within that time."""
_ID: Final = re.compile(r"[\w.:%@=+/-]{1,300}", re.ASCII)
_GRAVEST: Final = (DONT, WORD, STUCK, STOPPED, LIMIT, RESTS, WENT)
WORKS: Final = frozenset(("preparing", "starting", "running", "waiting"))
"""How T3 calls a turn that runs."""
ENDED: Final = frozenset(("completed",))
"""How it calls one that has ended by itself, after which a thread rests. Not one that was stopped (`threads.BY_HAND`), and of a thread
that somebody has settled it says nothing here."""
_STILL: Final = {STOPPED: ("failed",), LIMIT: ("failed",)}
"""What was only seen of a thread holds no longer once it goes on or is settled."""
NO_STOPS: Final = "could not read which threads have stopped"
"""What a look says of itself then."""
NO_QUEUE: Final = "could not read which messages wait in T3's queue"
NO_DESK: Final = "could not read what lies on the desks of the leads"
NO_READINGS: Final = "could not read which commits readers have"

_DDL: Final = """
CREATE TABLE IF NOT EXISTS desk_lines(
  thread TEXT NOT NULL, unit TEXT NOT NULL, lead TEXT NOT NULL, ready INTEGER NOT NULL,
  text TEXT NOT NULL, unchecked TEXT NOT NULL, branch TEXT NOT NULL, tip TEXT NOT NULL, file TEXT NOT NULL,
  at REAL NOT NULL, asked TEXT NOT NULL DEFAULT '', seen TEXT NOT NULL DEFAULT '', different TEXT NOT NULL DEFAULT '',
  route TEXT NOT NULL DEFAULT '', said REAL NOT NULL DEFAULT 0, ticket TEXT NOT NULL DEFAULT '', PRIMARY KEY(thread, unit)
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
CREATE TABLE IF NOT EXISTS desk_due(key TEXT PRIMARY KEY, at REAL NOT NULL) STRICT, WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS desk_began(thread TEXT PRIMARY KEY, at REAL NOT NULL) STRICT, WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS desk_past(
  at REAL NOT NULL, thread TEXT NOT NULL, unit TEXT NOT NULL, lead TEXT NOT NULL, kind TEXT NOT NULL
) STRICT;
CREATE INDEX IF NOT EXISTS desk_reports ON desk_past(thread, lead, at) WHERE kind IN ('ready', 'report');
CREATE INDEX IF NOT EXISTS desk_questions ON desk_past(at, kind) WHERE kind GLOB 'once:*' OR kind GLOB 'follow:*';
"""
"""`desk_marks` is what a lead of this machine has done with a line or a question. `seen` and `over` are the time of the
state that was read or taken, by the clock of whoever wrote it, so a newer state counts as new. Only where a mark says what runs
(`RUNS`) `seen` is when that was looked at. `first` is when it was read first, by the clock here. Who has read it stands in a row of
its own (`read_by`). `desk_heirs` is who leads now in the place of whom. `desk_led` is who gave each thread its work, and nobody if a
person did: once it has moved, T3 keeps nothing of it. `desk_due` is when somebody has to look again. `desk_began` is when a lead has
read something of it for the first time. `desk_past` has every state that was said, so that a thread finds its lead again."""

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
_STATE: Final = f"""
    SELECT r.status FROM {_RUNS} r INDEXED BY {_RUNS}_thread_ordinal_idx
     WHERE r.thread_id = ? AND {threads.began("r")} ORDER BY r.ordinal DESC LIMIT 1
"""
_CLOSED: Final = f"""
    SELECT j.value, ({_STATE.replace("= ?", "= j.value")}) FROM json_each(?) j
"""
_CAME: Final = f"""
    SELECT m.updated_at, {_json("m", "text")} FROM {_MESSAGES} m INDEXED BY {_MESSAGES}_latest_user_idx
     WHERE m.thread_id = ? AND m.role = 'user' AND m.updated_at >= ? ORDER BY m.updated_at DESC LIMIT 200
"""
# The first message of an agent to this thread that names a question by its number.
_ASKED: Final = f"""
    SELECT m.updated_at, {_json("m", "text", "linkedSender.environmentId", "linkedSender.threadId", "senderThreadId", "linkedSender.title")}
      FROM {_MESSAGES} m INDEXED BY {_MESSAGES}_latest_user_idx
     WHERE m.thread_id = ?1 AND m.role = 'user' AND m.updated_at >= ?2 AND {_json("m", "createdBy")} = 'agent'
       AND instr({_json("m", "text")}, ?3) > 0
     ORDER BY m.updated_at LIMIT 1
"""


class Line(NamedTuple):
    """What holds of a unit now. `at` is the time by the clock of whoever wrote it, and `when` by the clock here. A verdict on a hand-in
    renews both, for it is news. `said` stays: when its writer said it, by the clock here. `ticket` is that of a hand-in, see `ticket_of.of_hand`."""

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
    asked: str = ""
    seen: str = ""
    different: str = ""
    route: str = ""
    original: Address | None = None
    said: float = 0.0
    ticket: str = ""

    @property
    def note(self) -> bool:
        """Said once to somebody. It says nothing of how the piece stands, or what its writer is at."""
        return self.route == ONCE and not self.ready

    @property
    def key(self) -> str:
        return key(self.sender[1], self.unit)

    @property
    def short(self) -> str:
        """What a message calls it, so that it is known which one has come."""
        return short(*self.sender, self.unit, self.at)


class Ask(NamedTuple):
    """What cannot wait. `over` is when whoever said it took it back. What was seen from `OUTSIDE` ends with the state.

    `ways` are the providers with which whoever waits for a reader can let it go on, and `word` is whether its machine does what they say
    of it (`go_on`), or None if it has a harness that doesn't know that. `called` is the kind that only a newer harness knows."""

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
    ways: Sequence[str] = ()
    word: bool | None = None
    route: str = ""
    original: Address | None = None
    called: str = ""


class Mark(NamedTuple):
    """The last field is the time a unit was taken or a question was answered, or the first read time for other marks, by our
    clock."""

    seen: float
    over: float
    said: str
    first: float


_NONE: Final = Mark(0, 0, "", 0)


class Assignment(NamedTuple):
    """A writer changes leads. A question can outlive even the report that named the previous one."""

    when: float
    writer: Address
    lead: Address
    previous: Address = NOBODY


def _assignment(old: str, new: str, when: float) -> Assignment:
    machine, thread, *previous = new.removeprefix(LED).split("\t", 2)
    return Assignment(
        when,
        neighbours.address(old.partition("\t")[2]),
        (machine, thread),
        neighbours.address(previous[0]) if previous else NOBODY,
    )


@dataclass
class World:
    """What all machines have said, as far as it is known here. `lost`: on which of them a don't, a stop or a verdict can be missing, and why."""

    here: str
    at: float = 0
    lines: list[Line] = field(default_factory=list[Line])
    asks: list[Ask] = field(default_factory=list[Ask])
    marks: dict[str, Mark] = field(default_factory=dict[str, Mark])
    moved: dict[Address, Address] = field(default_factory=dict[Address, Address])
    states: dict[Address, str] = field(default_factory=dict[Address, str])
    machines: dict[str, str] = field(default_factory=dict[str, str])
    """Of each machine why its list doesn't count right now. Empty if it does."""
    unread: set[str] = field(default_factory=set[str])
    """Whose list is here and can't be read."""
    listed: dict[str, float] = field(default_factory=dict[str, float])
    """When each list was up to date."""
    left: dict[Address, float] = field(default_factory=dict[Address, float])
    """When a thread has left for another machine."""
    done: set[Address] = field(default_factory=set[Address])
    """Children of T3 that have done their task. A message to one starts a new task."""
    rested: dict[Address, str] = field(default_factory=dict[Address, str])
    """How the last turn ended of each thread that T3 itself has settled. What it has out comes back to it."""
    alive: dict[Address, float] = field(default_factory=dict[Address, float])
    """When a thread has last handed something out. It was there then, whatever an older list says."""
    led: dict[Address, Address] = field(default_factory=dict[Address, Address])
    """Who gave a thread its work. `NOBODY` if a person did. It isn't in here if that isn't known."""
    noted: dict[Address, float] = field(default_factory=dict[Address, float])
    """When it was noted who gave a thread its work."""
    moves: dict[Address, Address] = field(default_factory=dict[Address, Address])
    """The same thread at another address. `moved` has whoever took over as well."""
    unseen: set[str] = field(default_factory=set[str])
    """The machines of which nobody can say right now who has stopped there."""
    lost: dict[str, str] = field(default_factory=dict[str, str])
    blind: list[str] = field(default_factory=list[str])
    """What can't be seen or told right now, though the desk itself can be read."""
    last: dict[Address, float] = field(default_factory=dict[Address, float])
    """When something last happened in a thread that can still go on."""
    trouble: str = ""
    """Why nobody can say what the other machines have. Empty if everything was read."""
    repos: dict[Address, Collection[str]] = field(
        default_factory=dict[Address, Collection[str]]
    )
    """In which repositories a thread works, by the name that they have on every machine."""
    projects: dict[Address, str] = field(default_factory=dict[Address, str])
    heirs: list[tuple[float, Address, Address]] = field(
        default_factory=list[tuple[float, Address, Address]]
    )
    """Who leads in the place of whom, and since when."""
    heard: dict[tuple[str, Address], float] = field(
        default_factory=dict[tuple[str, Address], float]
    )
    """When a thread of this machine last heard from another one."""
    readings: dict[str, tuple[float, Row]] = field(
        default_factory=dict[str, tuple[float, Row]]
    )
    """What each machine says of its readings, and by how much its clock differs. `readings` reads it."""
    older: dict[str, Row] = field(default_factory=dict[str, Row])
    boards: dict[str, tuple[float, Row]] = field(
        default_factory=dict[str, tuple[float, Row]]
    )
    """What each machine says for the board, and how the open threads are called and when they last worked."""
    tickets: dict[str, tuple[float, Row]] = field(
        default_factory=dict[str, tuple[float, Row]]
    )
    """On which tickets each machine's threads work, and how much its clock differs. `ticket_of` reads it."""
    titles: dict[Address, tuple[str, float]] = field(
        default_factory=dict[Address, tuple[str, float]]
    )
    began: dict[Address, float] = field(default_factory=dict[Address, float])
    asked: dict[Address, float] = field(default_factory=dict[Address, float])
    queue_held: set[Address] = field(default_factory=set[Address])
    moving: set[Address] = field(default_factory=set[Address])
    words: list[Assignment] = field(default_factory=list[Assignment])
    local_words: dict[Assignment, str] = field(default_factory=dict[Assignment, str])
    """The local row keys, for conditional removal at publication. Other machines own their rows."""
    old_notices: bool = False
    past: list[tuple[float, Address, Address]] = field(
        default_factory=list[tuple[float, Address, Address]]
    )
    """Before explicit assignments a report could name a lead, even after another report replaced it."""
    spoke: list[tuple[float, Address, Address, float]] = field(
        default_factory=list[tuple[float, Address, Address, float]]
    )
    """Who has written to whom in T3, or T3 itself in the place of a helper that has ended: when by our clock, by whom, to whom, and when by
    the clock there."""
    reported: list[tuple[float, Address, Address, float]] = field(
        default_factory=list[tuple[float, Address, Address, float]]
    )
    """The same of what was said on a desk, also when something newer has taken its place there."""
    still: dict[Address, tuple[bool, str]] = field(
        default_factory=dict[Address, tuple[bool, str]]
    )
    """Of each thread that rests, whether something of its own wakes it, and its last words (`threads.ends`)."""
    origins: dict[Address, tuple[str, Collection[str]]] = field(
        default_factory=dict[Address, tuple[str, Collection[str]]]
    )
    """Identity only. Old addresses must never become open, eligible or wakeable from these facts."""
    handed_in: dict[Address, set[str]] = field(default_factory=dict[Address, set[str]])
    roots: dict[str, Collection[str]] = field(
        default_factory=dict[str, Collection[str]]
    )
    fresh: bool = False
    """Whether T3 was asked how the threads of this machine are, and not only the last look."""
    known: Any = field(default=None, repr=False, compare=False)
    """What `who_hears` puts together once for all its answers."""
    newest: dict[tuple[Address, str], Line] = field(
        default_factory=dict[tuple[Address, str], Line]
    )
    last_line: dict[Address, Line] = field(default_factory=dict[Address, Line])
    halted: dict[tuple[Address, str], float] = field(default_factory=dict[tuple[Address, str], float])  # fmt: skip
    verdicts: dict[str, str] = field(default_factory=dict[str, str])
    told: dict[str, tuple[str, float]] = field(
        default_factory=dict[str, tuple[str, float]]
    )
    """What each machine is called, and from when it is what is known of it."""

    def now(self, address: Address) -> Address:
        """Where a thread is now, or who leads in its place."""
        from harness_core import who_hears

        return who_hears.whose(self, address)

    @property
    def keys(self) -> set[str]:
        """How the tickets of the projects begin that Colophon has: `ABC` for `ABC-12`."""
        return {key for _, said in self.tickets.values() for key in said.get("keys", ())}  # fmt: skip

    def typed(self, address: Address) -> Address:
        """The same thread by the ID of its machine, if somebody has typed the name of that machine."""
        ids = {name: id_ for id_, (name, _) in self.told.items()}
        return ids.get(address[0], address[0]), address[1]

    def hears(self, one: Line | Ask) -> Hears:
        """Who hears of this now, and how."""
        from harness_core import who_hears

        return who_hears.news(self, one)

    def mark(self, what: str) -> Mark:
        return self.marks.get(what, _NONE)

    def read(self, one: Line | Ask, whom: Address | None = None) -> bool:
        """Whether this person has read it, or else whoever hears of it now."""
        from harness_core import who_hears

        whom = whom or self.hears(one).whom or one.lead
        return who_hears.has_read(self, one, whom)

    def dealt(self, line: Line) -> float:
        """Since when nobody has to do anything about a line: its lead has taken it, it is on the main line, or it was stopped by name."""
        mark = self.mark(line.key)
        return mark.first or mark.over if mark.over >= line.at else self.dropped(line)  # fmt: skip

    def unfinished(self) -> dict[Address, Line | Ask]:
        """The newest thing that each thread has left open on a desk, and so whose work it is. A question to one person says nothing of that."""
        asks = [(ask.when, ask) for ask in self.asks if ask.kind in KINDS and ask.route != ONCE and self.open(ask)]  # fmt: skip
        lines = [(line.said, line) for line in self.latest() if line.ready and line.route != ONCE and not self.dealt(line)]  # fmt: skip
        both = sorted((*asks, *lines), key=lambda one: one[0])
        return {self.now(one.sender): one for _, one in both if is_thread(one.sender)}

    def dropped(self, one: Line | Ask) -> float:
        """Since when its piece is stopped by name (`harness desk stop NAME`). What is said after that is new."""
        when = self.halted.get((self.now(one.sender), one.unit), 0)
        return when if when >= (one.said if isinstance(one, Line) else one.when) else 0

    def became(self, line: Line) -> str:
        """What has become of a line that is over, in words. Nothing if it isn't. A report is over once it was read and its writer is gone
        or at something else."""
        mark = self.mark(line.key)
        if mark.over >= line.at:
            return mark.said or "dealt with"
        if self.dealt(line):
            return "stopped"
        who = self.now(line.sender)
        there = who in self.states and who not in self.done and self.last_line.get(who, line) == line  # fmt: skip
        return "" if line.ready or there or not self.read(line) else "read"

    def open(self, ask: Ask) -> bool:
        """Whether it still holds. This is the one place that says so, for every page and whoever has said it: nobody has answered it or
        taken it back, its piece isn't over, and the question behind it still has the same answer. In doubt it holds."""
        from harness_core import readings

        if ask.over or self.mark(ask.id).over >= ask.at or self.dropped(ask):
            return False
        if ask.kind == RESTS:
            return self.rests(ask.sender)
        if ask.kind in _STILL:
            return self._wanted(ask)
        line = self.newest.get((self.now(ask.sender), ask.unit))
        if ask.text.startswith(readings.STOOD[2]):
            return not line or not (self.dealt(line) or line.tip in self.verdicts or ask.at < line.at)  # fmt: skip
        if not line or not line.ready or not (end := self.dealt(line)):
            return True
        if self.mark(line.key).said not in (LIVE, LANDED):
            return True
        return ask.at > line.at and (ask.kind == DONT or ask.when > end)

    def rests(self, who: Address) -> bool:
        """Whether it is open, its last turn has ended by itself, and it isn't on its way to another machine. Whoever is settled owes nothing,
        also if T3 did that by itself: it settles a task once its result is there, and brings that to whoever gave it. Before somebody is
        woken T3 is asked again (`who_hears.fresh`), and by then it can have gone on, been stopped or been settled."""
        return self.states.get(who) in ENDED and who not in self.moving

    def _wanted(self, ask: Ask) -> bool:
        """Whether a thread that stands still has anything left to do. Whoever has handed in has nothing, unless its reader has said no or
        it has begun something else since."""
        if ask.sender[0] == self.here and self.states.get(ask.sender) not in _STILL[ask.kind]:  # fmt: skip
            return False
        who = self.now(ask.sender)
        lines = [line for (one, _), line in self.newest.items() if one == who and not line.note]  # fmt: skip
        last = max(lines, key=lambda line: line.said, default=None)
        if not last or not last.ready:
            return True
        begun = self.began.get(who, 0) > last.said
        return begun or any(self.verdicts.get(x.tip) == "fix" and x.ready and not self.dealt(x) for x in lines)  # fmt: skip

    def latest(self, lead: Address | None = None) -> list[Line]:
        """The most recent line of each writer and unit, including lines written before a move."""
        newest: dict[tuple[Address, str], Line] = {}
        for line in self.lines:
            if lead is not None and not self.on(line, lead):
                continue
            name = self.now(line.sender), line.unit
            if name not in newest or newest[name].said < line.said:
                newest[name] = line
        return list(newest.values())

    def units(self, project: str, mine: Address | None = None) -> list[Line]:
        """One state per unit across leads. A named project supplies all its repositories, wherever they are."""
        if mine is None:
            repos = {
                repo
                for who, title in self.projects.items()
                if title == project
                for repo in self.repos.get(who, ())
            }
        elif mine[1] and mine in self.repos:
            repos = set(self.repos[mine])
        else:
            repos = works_in(Path.cwd())
        if not project and not repos:
            raise No(
                "desk_no_project",
                "This folder has no known project. Name one with `harness desk units PROJECT`.",
            )
        newest: dict[str, Line] = {}
        for line in self.lines:
            if line.note or line.sender[1].startswith(NOTICED):
                continue
            writer = threads.follow(self.moves, line.sender)
            if writer not in self.projects and writer not in self.repos:
                writer = self.now(line.lead)
            theirs = self.repos.get(writer, ())
            if repos and theirs:
                if repos.isdisjoint(theirs):
                    continue
            elif not project or self.projects.get(writer) != project:
                continue
            if line.unit not in newest or newest[line.unit].said < line.said:
                newest[line.unit] = line
        return sorted(newest.values(), key=lambda x: (-x.when, x.unit))

    def said_by(self, mine: Address) -> tuple[list[Line], list[Ask]]:
        """What a thread has on the desks of others, also from before it moved."""
        lines = [line for line in self.lines if self.now(line.sender) == mine]
        newest = {line.unit: line for line in sorted(lines, key=lambda x: x.said)}
        asks = [ask for ask in self.asks if self.now(ask.sender) == mine]
        return [*newest.values()], [ask for ask in asks if not ask.over and ask.kind in KINDS]  # fmt: skip

    def on(self, one: Line | Ask, lead: Address) -> bool:
        """Whether it lies on this desk. Whoever has taken over from their own lead has nothing to tell themselves. What a lead
        can't hear lies on the desk of whoever is above as well. Without a thread it is a person, for what nobody else hears."""
        if not lead[1]:
            from harness_core import who_hears

            return who_hears.nobody_yet(self, one)
        if self.now(one.sender) == lead:
            return False
        return self.now(one.lead) == lead or self.hears(one).whom == lead

    def of(self, lead: Address) -> tuple[list[Line], list[Ask]]:
        """What lies on this desk, the gravest first: what is open, what is ready, and the reports that this lead hasn't been shown yet."""
        lines = [x for x in self.latest(lead) if not self.dealt(x) and (x.ready or not lead[1] or not self.read(x, lead))]  # fmt: skip
        asks = [ask for ask in self.asks if self.open(ask) and self.on(ask, lead)]
        asks = [ask for ask in asks if ask.kind != WENT or lead[1] and not self.read(ask, lead)]  # fmt: skip
        lines.sort(key=lambda line: (not line.ready, line.when))
        asks.sort(key=lambda ask: (_GRAVEST.index(ask.kind), ask.when))
        return lines, asks


def _seconds(text: object) -> float:
    with suppress(TypeError, ValueError):
        return datetime.fromisoformat(str(text)).timestamp()
    return 0.0


def key(thread: str, unit: str) -> str:
    return hashlib.sha256(f"{thread}\n{unit}".encode()).hexdigest()[:_KEY_SIZE]


def read_by(one: Line | Ask, whom: Address) -> str:
    """The mark that this person has read it. What somebody else has read is still new to them."""
    name = one.key if isinstance(one, Line) else one.id
    return f"{name}.{key(*whom)[:SHORT]}"


def short(machine: str, thread: str, unit: str, at: float) -> str:
    """Another one for each state of a unit, or the message of the last one would stand for the next one too."""
    return key(f"{machine}\n{thread}\n{unit}", str(float(at)))[:SHORT]


class No(HarnessError):
    """A refusal with a sentence for whoever ran the command. A hook reads this file, and `work` takes long to load."""

    def __init__(self, code: str, said: str) -> None:
        super().__init__(code)
        self.said = said


def store(state: Path) -> Path:
    return state / "desk" / "desk.sqlite3"


@contextmanager
def writing(
    state: Path, wait: float = 5, also: str = ""
) -> Generator[sqlite3.Connection]:
    """`also` are tables that another file keeps here. Whoever comes first makes all of them, or the next one finds half."""
    with migration_view.writing(state, store(state), wait, also=_DDL + also) as db:
        yield db


_LED: Final = "SELECT 1 FROM sqlite_master WHERE name = 'desk_led'"


def _own(state: Path, now: float, wait: float = 1, *, history: bool = False) -> Row:
    """What the threads of this machine have said, and what its leads have done. What is old says nothing any more."""
    found: Row = {"lines": [], "asks": [], "marks": {}, "heirs": [], "blind": [], "led": {}}  # fmt: skip
    with migration_view.opened(store(state), wait) as db:
        if db is None:
            return found
        db.row_factory = sqlite3.Row
        ask = "SELECT * FROM desk_lines WHERE at > ? OR thread GLOB ?"
        for row in db.execute(ask, (now - KEPT_S, NOTICED + "*")):
            if row["at"] <= now - KEPT_S and row["thread"].startswith(NOTICED + LED):
                found["old_notices"] = True
            else:
                found["lines"].append(dict(row))
        ask = "SELECT * FROM desk_asks WHERE at > ?"
        found["asks"] = [dict(row) for row in db.execute(ask, (now - PAST_S,))]
        if found["asks"]:
            routes = {
                kind.partition(":")[2]: kind.partition(":")[0]
                for (kind,) in db.execute(
                    "SELECT kind FROM desk_past WHERE at > ? AND (kind GLOB 'once:*' OR kind GLOB 'follow:*')",
                    (now - PAST_S,),
                )
            }
            for ask_ in found["asks"]:
                if route := routes.get(ask_["id"]):
                    ask_["route"] = route
        for row in db.execute("SELECT * FROM desk_marks"):
            what, seen, over = row["what"], row["seen"], row["over"]
            taken = over and (over == seen or row["said"] in RUNS) and (len(what) == _KEY_SIZE or row["said"])  # fmt: skip
            found["marks"][what] = [
                seen,
                over,
                row["said"],
                row["at"] if taken else row["first"],
            ]
        if db.execute(
            "SELECT 1 FROM sqlite_master WHERE name = 'desk_heirs'"
        ).fetchone():
            heirs = db.execute("SELECT old, new, at FROM desk_heirs")
            found["heirs"] = [[*row] for row in heirs]
        if db.execute(_LED).fetchone():
            led = db.execute("SELECT thread, lead, at FROM desk_led")
            found["led"] = {id_: [lead, when] for id_, lead, when in led}
        if history:
            ask = """SELECT max(at), thread, lead FROM desk_past
                     WHERE kind IN ('ready', 'report') AND at > ? GROUP BY thread, lead"""
            found["past"] = db.execute(ask, (now - 3 * KEPT_S,)).fetchall()
            ask = """SELECT at, thread, lead FROM desk_past
                     WHERE kind IN ('follow', 'once', 'ready', 'report') AND at > ? ORDER BY at DESC"""
            found["spoke"] = db.execute(ask, (now - _EACH_S,)).fetchall()
        blind = db.execute("SELECT what FROM desk_told WHERE thread = '' AND what LIKE 'blind:%'")  # fmt: skip
        found["blind"] = [row[0].split(":", 2)[-1] for row in blind]
    return found


_SUBJECT: Final = re.compile(rf"(?:own:|taken:)?([0-9a-f]{{{_KEY_SIZE}}}|[0-9a-f]{{6}})(?=\.|$)")  # fmt: skip


def _needed(
    marks: Mapping[str, Sequence[Any]], named: Collection[str], now: float
) -> Row:
    """The marks that go to the other machines. What is dealt with, and whose commit it is, goes along whole as long as a machine names it, and
    for a day in any case: whatever they don't hear of lies on their desks again. The newest of all others get the rest of the room: who has
    read something, was woken for it, or heard of a promise."""

    def gone(name: str) -> bool:
        its = _SUBJECT.match(name)
        return bool(named and its and its[1] not in named)

    held = {name for name, mark in marks.items() if mark[1] or name.startswith(_OWN)}
    whole = {name: marks[name] for name in held if marks[name][3] > now - 86_400 or not gone(name)}  # fmt: skip
    read = sorted(marks.keys() - held, key=lambda name: -marks[name][3])
    return whole | {name: marks[name] for name in read[: max(2 * MOST, 4 * MOST - len(whole))]}  # fmt: skip


def everywhere(
    state: Path,
    now: float,
    names: Collection[str] = (),
    left: Mapping[str, float] = MappingProxyType({}),
    stops: Collection[Row] = (),
    named: Collection[str] = (),
) -> Row:
    """For the other machines: what is open, and for some days what is over. Who gave these threads their work, when those have
    `left` that are on another machine now, and which have stopped here. `named` is every line and question that any machine still has, or
    nothing if one of them can't be read right now."""
    said = _own(state, now, history=True)
    active = set(names) | left.keys()
    lines = sorted(
        (row for row in said["lines"] if not row["thread"].startswith(NOTICED + LED)),
        key=lambda row: -row["at"],
    )[:SENT]
    lines.extend(
        row for row in said["lines"] if row["thread"].startswith(NOTICED + LED)
    )
    current = {(line["thread"], line["lead"], line["at"]) for line in lines}
    asks = [row for row in said["asks"] if not row["over"] or row["over"] > now - OVER_S]  # fmt: skip
    return {
        "lines": lines,
        "past": [
            [at, thread, lead]
            for at, thread, lead in said.get("past", ())
            if thread in active and (thread, lead, at) not in current
        ],  # fmt: skip
        "spoke": [[*row] for row in said.get("spoke", ()) if row[1] in active][
            : 4 * MOST
        ],  # fmt: skip
        "asks": sorted(asks, key=lambda row: -row["at"])[:SENT],
        "led": dict(
            sorted(
                ((id_, both) for id_, both in said["led"].items() if id_ in active),
                key=lambda one: -one[1][1],
            )[: 4 * MOST]
        ),
        "left": dict(sorted(left.items(), key=lambda one: -one[1])[: 4 * MOST]),
        "stops": [*stops][:MOST],
        "marks": _needed(said["marks"], named, now),
        "heirs": said["heirs"],
    }


def _known(ask: Ask, kinds: Collection[str], usual: str) -> Ask:
    """A newer harness can have written a kind that nobody here knows. It can't wait either, so it counts as the `usual` one, and `asked`
    shows its own word for it."""
    return ask if ask.kind in kinds else ask._replace(kind=usual, called=ask.kind)


def _add(world: World, machine: str, said: Row, shift: float) -> None:
    def address(joined: str) -> Address:
        return neighbours.address(joined)

    for name, project, repos in said.get("origins", ()):
        world.origins[machine, name] = project, repos
    for row in said.get("lines", ()):
        whose: Row = {"sender": (machine, row["thread"]), "when": row["at"] + shift}
        whose |= {"lead": address(row["lead"]), "ready": bool(row["ready"])}
        about = (
            {
                "asked": "",
                "seen": "",
                "different": "",
                "route": "",
                "original": None,
                "ticket": "",
            }
            | row
            | whose
            | {"said": (row.get("said") or row["at"]) + shift}
        )
        world.lines.append(Line(**{name: about[name] for name in Line._fields}))
    for row in said.get("asks", ()):
        whose = {"sender": (machine, row["thread"]), "when": row["at"] + shift}
        about = (
            {"route": "", "original": None, "called": ""}
            | row
            | whose
            | {"lead": address(row["lead"]), "ways": (), "word": None}
        )
        ask = Ask(**{name: about[name] for name in Ask._fields})
        world.asks.append(_known(ask, KINDS, WORD))
    for old, new, when in said.get("heirs", ()):
        if old.startswith(LED):
            if (
                not new.startswith(LED)
                or old.count("\t") != 2
                or new.count("\t") not in (1, 3)
            ):
                continue
            word = _assignment(old, new, when + shift)
            world.words.append(word)
            if machine == world.here:
                world.local_words[word] = old
        else:
            world.heirs.append((when + shift, address(old), address(new)))
    for when, thread, to in said.get("past", ()):
        world.past.append((when + shift, (machine, thread), address(to)))
    for when, thread, to in said.get("spoke", ()):
        world.reported.append((when + shift, (machine, thread), address(to), when))
    for what, (seen, over, text, first) in said.get("marks", {}).items():
        if what.startswith(GOES):
            seen, over = seen + shift, over + shift
        last = world.mark(what)
        if (over, seen) > (last.over, last.seen):
            world.marks[what] = Mark(seen, over, text, first + shift)


AGAIN: Final = "again"
"""In the place of what is done meanwhile, for an account that has room again by now."""
ITSELF: Final = "itself"
"""The same for a thread that goes on by itself once there is room."""


def clock(at: float) -> str:
    """With the zone, because our machines don't all have the same one."""
    return time.strftime("%H:%M %Z", time.localtime(at))


def _until(seconds: float) -> str:
    """Rounded up, so that nobody comes too early."""
    minutes, hours = math.ceil(seconds / 60), math.ceil(seconds / 3600)
    if minutes < 60:
        return f"{minutes} min"
    return f"{hours} h" if hours <= 48 else f"{math.ceil(seconds / 86_400)} days"


def _stops(world: World, machine: str, said: Row, shift: float) -> None:
    """The threads of this machine that stand still. A reader of ours is left out, because another one takes its place by itself. One that
    may go on by itself is told only after that. `who_hears.also` decides whether the last sender needs a copy."""
    from harness_core import readings

    for row in said.get("stops", ()):
        if row["thread"].startswith(readings.OURS):
            continue
        resets, when = row["resets"] and row["resets"] + shift, row["at"] + shift
        left = resets - world.at if resets else 0
        said_, again = row["text"], AGAIN if left < 0 else ""
        if row["kind"] == WENT:
            said_, again = f"stopped at {clock(resets)}, its account was empty, and has gone on with {said_} since {clock(when)}", ""  # fmt: skip
        elif left > 0 and row.get("goes"):
            said_, again = f"{said_}. It goes on by itself in {_until(left)} at the latest, at {clock(resets)}", ITSELF  # fmt: skip
        elif left > 0:
            said_ += f", room again in {_until(left)} at the latest"
        if row.get("until"):
            when = max(when, row["until"] + shift - STOOD_S)
        what = row["kind"], said_, again, row["at"], 0, when, row.get("ways", ()), row.get("word")  # fmt: skip
        for lead in (NOBODY, *([neighbours.address(row["to"])] if row.get("to") else ())):  # fmt: skip
            ask = Ask(row["id"], (machine, row["thread"]), row["unit"], lead, *what)
            world.asks.append(_known(ask, OUTSIDE, STOPPED))


def _pieces(state: Path, world: World, wait: float) -> None:
    """What `World.open` goes by: the last word on each piece and of each writer, the verdict on its commit, and since when it is stopped.
    A stop of all readers stops no piece."""
    from harness_core import readings, who_hears

    world.newest = {(world.now(line.sender), line.unit): line for line in world.latest()}  # fmt: skip
    world.last_line = {who: line for (who, _), line in sorted(world.newest.items(), key=lambda one: one[1].said) if not line.note}  # fmt: skip
    ready = [line for line in world.newest.values() if line.ready and line.tip]
    with suppress(*readings.broken()):
        its = readings.known(state, world, world.at, {line.tip for line in ready}, wait=wait)  # fmt: skip
        world.verdicts = {tip: one.state for (tip, whose), one in its.tips.items() if not whose and one.state != readings.VOID}  # fmt: skip
        named = {one.unit for one in its.stops if one.unit}
        for line in world.newest.values():
            if line.unit in named and (repo := world.mark(_itself(line)).said):
                for who in {world.now(line.sender), world.now(line.lead)} - {NOBODY}:
                    world.handed_in.setdefault(who, set()).add(repo)
        for one in (*world.newest.values(), *world.asks):
            if one.unit in named:
                lead = world.now(one.lead) if one.lead[1] else who_hears.leads(world, one.sender)  # fmt: skip
                if (stop := its.stopped(lead or world.now(one.sender), one.unit)) and stop.unit:  # fmt: skip
                    world.halted[world.now(one.sender), one.unit] = stop.when


def _rests(world: World) -> None:
    """A thread stands still and owes its lead an answer: they have written to it, and since then it has said nothing to them, no report,
    question, hand-in or message, and T3 hasn't told them of its end either. As long as something is out that will wake it, it only waits:
    something of its own (`still`), a reader at its piece, or a helper that works, waits itself or is just about to be told of. Its lead
    hears it once for each order, however often it rests after that. Only a message in its conversation is an order. A note on its desk wakes
    nobody and asks nothing, but what the thread itself says there is an answer. The time of an order is by the clock where it was written:
    by ours it differs a little after each exchange, and the same order would count as a new one. Who was stopped by hand or put away owes
    nothing."""
    from harness_core import readings, who_hears

    states, now_ = {**world.rested, **world.states}, cache(world.now)
    orders: dict[tuple[Address, Address], tuple[float, float]] = defaultdict(lambda: (0, 0))  # fmt: skip
    said: dict[tuple[Address, Address], float] = defaultdict(float)
    for when, sender, to, at in world.spoke:
        both = now_(sender), now_(to)
        orders[both] = max(orders[both], (when, at))
    own = [(x.said, x.sender, x.lead) for x in world.lines]
    own += [(x.when, x.sender, x.lead) for x in world.asks if x.kind in KINDS]
    for when, sender, to in chain((x[:3] for x in (*world.spoke, *world.reported)), own):  # fmt: skip
        both = now_(sender), now_(to)
        said[both] = max(said[both], when)

    owes: dict[Address, Ask] = {}
    for who, (_, words) in world.still.items():
        lead = who_hears.leads(world, who)
        if not lead or not world.rests(who):
            continue
        wrote, at = orders[lead, who]
        if who_hears.subject_captain(world, who) and (
            starter := who_hears.started_by(world, who)
        ):
            starter = now_(starter)
            request = orders[starter, who]
            if request[0] > said[who, starter]:
                wrote, at = max((wrote, at), request)
        if wrote > said[who, lead]:
            unit = unit_of(world.titles.get(who, (who[1], 0))[0])
            id_ = key(f"{who[1]}\n{RESTS}", str(at))[:6]
            owes[who] = Ask(id_, who, unit, lead, RESTS, words, "", at, 0, world.last.get(who, world.at))  # fmt: skip
    if not owes:
        return
    waits = {who for who, (wakes, _) in world.still.items() if wakes}
    for (who, _), x in world.newest.items():
        if x.ready and x.tip and not world.dealt(x) and world.at - x.said < who_hears.OLD_S and world.verdicts.get(x.tip, readings.OPEN) == readings.OPEN:  # fmt: skip
            waits.add(who)
    todo = [*waits, *(who for who, state in states.items() if state in WORKS or state == "queued")]  # fmt: skip
    todo += [who for who, ask in owes.items() if not world.read(ask, ask.lead)]
    while todo:
        if (lead := who_hears.leads(world, todo.pop())) and lead not in waits:
            waits.add(lead)
            todo.append(lead)
    world.asks += [ask for who, ask in owes.items() if world.at - ask.when >= REST_S and who not in waits]  # fmt: skip


def _part(found: World, machine: str, at: float, said: Row) -> None:
    """What one machine says. Of a child of T3 that has done its task the lead has the result. Earlier publishers reported a failed queue
    read only in the list of things that they couldn't read."""
    for old, to in said["moved"].items():
        found.moved[machine, old] = neighbours.address(to)
    shift = at - said["made"]
    found.readings[machine] = shift, said.get("readings", {})
    if said.get("older"):
        found.older[machine] = said["older"]
    found.boards[machine] = shift, said.get("board", {})
    found.tickets[machine] = shift, said.get("tickets", {})
    for id_, row in said["threads"].items():
        found.states[machine, id_] = row["state"]
        found.repos[machine, id_] = row["repos"]
        if machine == found.here and row.get("folder") and row["repos"]:
            found.roots[row["folder"]] = row["repos"]
        found.projects[machine, id_] = row["project"]
        found.titles[machine, id_] = row["title"], row["last"] + shift
        if row.get("began"):
            found.began[machine, id_] = row["began"] + shift
        elif row.get("no_start"):
            found.began[machine, id_] = 0
        if row.get("asked"):
            found.asked[machine, id_] = row["asked"] + shift
        if row["finished"]:
            found.done.add((machine, id_))
        else:
            found.last[machine, id_] = row["last"] + shift
    for id_, (state, finished, last) in said.get("rested", {}).items():
        found.rested[machine, id_] = state
        if info := said.get("rested_info", {}).get(id_):
            title, began = info
            found.titles[machine, id_] = title, last + shift
            found.began[machine, id_] = began + shift if began else 0
        if finished:
            found.done.add((machine, id_))
        else:
            found.last[machine, id_] = last + shift
    found.moving.update((machine, id_) for id_ in said.get("moving", ()))
    found.queue_held.update(
        (machine, id_) for id_ in said.get("waits", {}).get("held", ())
    )
    found.machines[machine] = said["trouble"] or (
        NO_QUEUE if NO_QUEUE in said["unread"] else ""
    )
    found.listed[machine] = at
    for old, (lead, when) in said.get("desk", {}).get("led", {}).items():
        found.led[machine, old] = neighbours.address(lead) if lead else NOBODY
        found.noted[machine, old] = when + shift
    for old, when in said.get("desk", {}).get("left", {}).items():
        found.left[machine, old] = when + shift
    its = {"desk": NO_DESK, "readings": NO_READINGS}
    if lost := [part for part, why in its.items() if why in said["unread"]]:
        from harness_core.words import told_at

        began = min(said.get("since", {}).get(part, said["made"]) for part in lost)
        found.lost[machine] = f"it {' and '.join(its[part] for part in lost)} since {told_at(began + shift)}"  # fmt: skip
        if machine != found.here:
            name = found.told[machine][0] or "Another machine"
            found.blind.append(f"{name}: {found.lost[machine]}. What stands here of that may be old or incomplete.")  # fmt: skip
    if why := said["trouble"] or (NO_STOPS in said["unread"] and "it could not be read"):  # fmt: skip
        found.unseen.add(machine)
        where = "here" if machine == found.here else "on another machine"
        found.blind.append(f"It can't be seen {where} right now which threads have stopped: {why}.")  # fmt: skip
    _stops(found, machine, said.get("desk", {}), shift)
    found.still |= {(machine, id_): (bool(wakes), last) for id_, (wakes, last) in said.get("still", {}).items()}  # fmt: skip
    for pair, when in chain(said["heard"].items(), said.get("told", {}).items()):
        to, _, sender = pair.partition("\t")
        found.spoke.append((when + shift, neighbours.address(sender), (machine, to), when))  # fmt: skip
    if machine != found.here:
        _add(found, machine, said.get("desk", {}), shift)
        return
    for name, project, repos in said.get("desk", {}).get("origins", ()):
        found.origins[machine, name] = project, repos
    for pair, when in said["heard"].items():
        to, _, sender = pair.partition("\t")
        found.heard[to, neighbours.address(sender)] = when


type Reports = dict[str, tuple[bytes, Row]]
_parts: Reports = {}


def decoded(previous: Reports, current: Reports, machine: str, packed: bytes) -> Row:
    """Decode each unchanged machine report once. Keep only the machines in the latest snapshot."""
    old = previous.get(machine)
    data = old[1] if old and old[0] == packed else json.loads(zlib.decompress(packed))
    current[machine] = packed, data
    return data


def _others(found: World, db: sqlite3.Connection | None) -> None:
    """One that is damaged takes nothing from the others. As long as a machine says nothing new, its last list holds."""
    global _parts
    current: dict[str, tuple[bytes, Row]] = {}
    ask = """SELECT machine, at, said, coalesce((SELECT name FROM machines WHERE id = machine), '')
               FROM parts WHERE name = 'threads'"""
    for machine, at, packed, name in db.execute(ask).fetchall() if db else ():
        found.told[machine] = name, at
        try:
            _part(found, machine, at, decoded(_parts, current, machine, packed))
        except _broken() as exc:
            found.trouble = _TROUBLE.format(type(exc).__name__)
            found.machines[machine] = f"what it said can't be read ({type(exc).__name__})"  # fmt: skip
            found.unread.add(machine)
    _parts = current
    heard = db.execute("SELECT id, heard FROM machines").fetchall() if db else ()
    for machine, at in heard:
        if machine == found.here or machine not in found.machines:
            continue
        found.listed[machine] = at
        if (silent := found.at - at) > neighbours.SILENT_S:
            found.machines[machine] = f"it was last heard {since(silent)} ago"


_TROUBLE: Final = "What agents on other machines have said can't be read here right now ({})."  # fmt: skip


def _broken() -> tuple[type[Exception], ...]:
    odd = ArithmeticError, AttributeError, LookupError, TypeError
    return *neighbours.broken(), zlib.error, *odd


def _origins(found: World, wait: float) -> None:
    """Keep a report's own points of reference, even if the desks change hands or disappear from the next look. A desk handed
    over elsewhere may still have its only project record here, before a move. Only addresses still needed are carried, never
    the whole history of closed threads."""
    from harness_core import words

    here = found.here
    needed = {old for _, old, _ in found.heirs}
    needed.update(found.rested)
    for _, sender, to in found.past:
        needed.update((sender, to))
    for one in (*found.lines, *found.asks):
        if (
            not one.route
            and not one.sender[1].startswith(NOTICED)
            and (isinstance(one, Line) or one.kind == WORD)
        ):
            needed.update((one.sender, one.original or one.lead))
    needed.update(threads.follow(found.moves, who) for who in list(needed))
    needed.update(
        old
        for old in found.moves
        if old[0] == here and threads.follow(found.moves, old) in needed
    )
    missing: set[str] = set()
    for who in needed:
        if who[0] != here:
            continue
        project, repos = found.origins.get(who, ("", ()))
        project = found.projects.get(who) or project
        repos = found.repos.get(who) or repos
        if project or repos:
            found.origins[who] = project, repos
        else:
            missing.add(who[1])
    if missing and here:
        try:
            places = words.places_of(missing, wait)
        except HarnessError, sqlite3.Error, OSError:
            found.blind.append(
                "T3 cannot confirm the projects of earlier reports. They cannot name a new lead without evidence."
            )
        else:
            for name, place in places.items():
                if place.title:
                    found.origins[here, name] = (
                        place.title,
                        found.roots.get(place.root, ()),
                    )
    found.origins = {
        who: data
        for who, data in found.origins.items()
        if who[0] != here or who in needed
    }


def world(state: Path, here: str, wait: float = 1) -> World:
    """All of it. What other machines have said went through the door of the list when it came."""
    from harness_core import who_hears

    found = World(here, time.time())
    try:
        with neighbours.opened(state, min(0.2, wait)) as db:
            _others(found, db)
    except _broken() as exc:
        found.trouble = _TROUBLE.format(type(exc).__name__)
    own = _own(state, found.at, wait, history=True)
    _add(found, here, own, 0)
    found.old_notices = bool(own.get("old_notices"))
    for id_, (lead, when) in own["led"].items():
        found.led[here, id_] = neighbours.address(lead) if lead else NOBODY
        found.noted[here, id_] = when
    typed = {x.lead for x in (*found.lines, *found.asks)} - {NOBODY}
    found.moves = found.moved | {x: to for x in typed if (to := found.typed(x)) != x}
    found.blind += own["blind"]
    heirs: dict[Address, Address] = {}
    for _, old, new in sorted(found.heirs):
        heirs.pop(new, None)
        heirs[old] = new
    found.moved |= heirs
    _origins(found, wait)
    who_hears.bring(found)
    _pieces(state, found, wait)
    _rests(found)
    _led_by(found)
    return found


_KEPT_S: Final = 5
_LACKS_S: Final = 1
_kept: dict[str, tuple[float, object, object, Any]] = {}


def kept[T](
    what: str,
    state: Path,
    make: Callable[[], T],
    *stores: Path,
    lacks: Callable[[T], bool] = lambda _: False,
    lists: Sequence[Path] = (),
) -> T:
    """The same picture for all that is asked within a few seconds in one program. With many machines it takes a while to put
    together, and between two steps of every agent several parts want it.

    What was said to somebody stands in one of the `stores`. Once one of them has changed the picture is made anew, so nothing
    is said twice. What the other machines have said may be those few seconds older. How the stores were is noted before the picture is
    made, so whoever writes meanwhile isn't missed.

    A picture that `lacks` something is also made anew once its `lists` have changed, and after a second in any case, because a lock that was
    let go has changed nothing in them. So while they are locked one step a second waits for them, and not every step."""

    def stamp(*of: Path) -> object:
        found: list[object] = [state]
        for at in of:
            for one in (at, at.with_name(at.name + "-wal")):
                with suppress(OSError):
                    info = one.stat()
                    found.append((one.name, info.st_mtime_ns, info.st_size))
        return found

    now, mark, missing = time.monotonic(), stamp(*stores), stamp(*lists)
    old = _kept.get(what)
    if old and now < old[0] and old[1] == mark and old[2] in (None, missing):
        return cast(T, old[3])
    made = make()
    _kept[what] = (now + _LACKS_S, mark, missing, made) if lacks(made) else (now + _KEPT_S, mark, None, made)  # fmt: skip
    return made


def glimpse(state: Path, here: str) -> World:
    """`world` for whoever only reads. Without the list of this machine nobody on it has a name, so a picture that lacks it is soon made anew.
    That of another machine can be missing for days, and is no reason."""
    return kept(
        f"desk {here}",
        state,
        lambda: world(state, here, HOOK_S),
        store(state),
        lacks=lambda found: here not in found.listed,
        lists=[neighbours.store(state)],
    )


def for_prompt(state: Path, mine: Address) -> World | None:
    """Read the small part of each current list that identifies subject desks. Check declarations made here even before the next list."""
    me = "\t".join(mine)
    with migration_view.opened(store(state), 0) as local:
        heirs = (
            local.execute("SELECT old, new, at FROM desk_heirs").fetchall()
            if local
            and local.execute(
                "SELECT 1 FROM sqlite_master WHERE name='desk_heirs'"
            ).fetchone()
            else []
        )
    found = World(mine[0], time.time())
    versions: dict[str, int] = {}
    with neighbours.opened(state, 0) as db:
        if db is None:
            return None
        heads = db.execute("""SELECT p.machine, p.number, p.at, h.said, m.heard
            FROM parts p LEFT JOIN kept h ON h.name = 'leaders:' || p.machine
            LEFT JOIN machines m ON m.id = p.machine WHERE p.name = 'threads'""").fetchall()
        possible = any(new == me for _, new, _ in heirs)
        for machine, number, at, raw, heard in heads:
            header: Row = json.loads(raw) if raw else {}
            if header.get("number") != number or header.get("at") != at:
                return None
            possible |= me in header["to"]
            versions[machine] = number
            found.told[machine] = "", at
            found.listed[machine] = heard or at
        if not possible:
            return None
        names = ["roles:" + machine for machine in found.told]
        kept = migration_view.kept(db, "refused", *names)
    for machine, (_, at) in found.told.items():
        one = kept.get("roles:" + machine)
        if (
            not one
            or one["number"] != versions[machine]
            or one["at"] != at
            or "threads" in kept.get("refused", {}).get(machine, {})
        ):
            return None
        heard = found.listed[machine]
        candidates = set(one["candidates"])
        if machine == found.here:
            candidates.add(mine[1])
        one["threads"] = {
            name: one["threads"][name] for name in candidates if name in one["threads"]
        }
        _part(found, machine, at, one)
        if machine == found.here:
            _add(found, machine, {**one["desk"], "heirs": heirs}, at - one["made"])
        else:
            found.listed[machine] = heard
    found.moves = found.moved.copy()
    for line in found.lines:
        who = found.now(line.sender)
        if not line.note and (
            who not in found.last_line or line.said > found.last_line[who].said
        ):
            found.last_line[who] = line
    return found


def _led_by(world: World) -> None:
    """Whoever leads those of whom something was seen. If nobody knows who gave them their work, whoever hears it is told so."""
    from harness_core import who_hears

    kept: list[Ask] = []
    for ask in world.asks:
        if ask.kind in (LIMIT, WENT, STOPPED) and ask.lead != NOBODY:
            if who_hears.also(world, ask.lead, ask.sender):
                kept.append(ask)
            continue
        if ask.kind in OUTSIDE and ask.kind != RESTS:
            lead = who_hears.leads(world, ask.sender) or NOBODY
            note = ""
            if who_hears.not_known(world, ask.sender):
                why = who_hears.of(world, ask.sender).why.partition(". ")[0]
                note = f" ({why[0].lower()}{why[1:]})"
            ask = ask._replace(lead=lead, text=ask.text + note)
        kept.append(ask)
    world.asks = kept


@contextmanager
def _t3() -> Generator[Any]:
    try:
        with t3_runs.table_reader(
            *(_COLUMNS, _INDEXES),
            functions=("coalesce", "instr", "json_extract", "json_valid"),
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
    can't say it: of a thread that came from another machine it keeps nothing that was before. The first message here of one
    that has come, or that a ticket has started, is from whomever, or from the harness."""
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
        elif name.startswith((CAME, MADE)):
            pass
        elif by == "agent" and (sender := linked or local):
            lead = str(there or here), str(sender)
        elif by == "user" and made != "agent":
            lead = NOBODY
        found[name] = threads.one_line(title, 160), lead
    return found


CAME: Final = "thread:import:"
"""So T3 calls a thread that has come from another machine."""
MADE: Final = "thread:harness-ticket:"
"""So begins the number of a thread that a ticket has started (`ticket_starts`). T3 would say that a person began it, and who leads it
stands in `desk_led` before it begins."""


def remember(state: Path, names: Collection[str], now: float) -> bool:
    """Note who gave these threads of this machine their work, as long as T3 can say it, and who did so for those. True if
    there was anything new. A thread may be open for months. What is older than any of them says nothing any more."""
    with migration_view.opened(store(state)) as db:
        ask = "SELECT thread FROM desk_led"
        there = db is not None and db.execute(_LED).fetchone()
        known = {row[0] for row in db.execute(ask)} if db and there else set[str]()
    here, leads, new = threads.machine(), dict[str, Address](), {*names} - known
    while new:
        found = {name: lead for name, (_, lead) in begun(new).items() if lead}
        known |= new
        leads |= found
        new = {thread for machine, thread in found.values() if machine == here} - known
    if leads:
        with writing(state) as db:
            rows = [(name, "\t".join(x) if x != NOBODY else "", now) for name, x in leads.items()]  # fmt: skip
            db.execute(
                """INSERT OR IGNORE INTO desk_led(thread, lead, at)
                   SELECT value ->> 0, value ->> 1, value ->> 2 FROM json_each(?)""",
                (json.dumps(rows),),
            )
            db.execute("DELETE FROM desk_led WHERE at < ?", (now - 4 * PAST_S,))
    return bool(leads)


def _expired(state: Path, found: World, names: Collection[str]) -> None:
    """At publication we have the actual open names. A missing or silent machine never proves closure. A newly handed commit and
    the expiry check share the same writer lock."""
    now, here = found.at, found.here
    if not found.old_notices and all(
        word.when > now - 3 * KEPT_S for word in found.local_words
    ):
        return

    from harness_core import board

    def current(who: Address) -> Address:
        return threads.follow(found.moves, who)

    active = {(here, name) for name in names}
    active.update(current(who) for who in (*found.rested, *found.moving))
    active.update(who for who in found.states if who[0] != here)
    active.update(current(one.sender) for one in (*found.lines, *found.asks))
    for machine, (_, said) in found.readings.items():
        active.update(
            current((machine, row["thread"])) for row in said.get("readings", ())
        )
    for machine, (shift, said) in found.boards.items():
        active.update(
            current((machine, row["thread"]))
            for kind in ("said", "handed")
            for row in said.get(kind, ())
            if row["at"] + shift >= now - board.WORK_S
        )
    last: dict[Address, float] = {}
    for one in found.words:
        who = current(one.writer)
        last[who] = max(one.when, last.get(who, 0))
    gone: list[tuple[str, float, Address]] = []
    for word, key_ in found.local_words.items():
        if found.trouble or word.when > now - 3 * KEPT_S:
            continue
        who = current(word.writer)
        if who[0] != here and found.machines.get(who[0], "unknown"):
            continue
        if who in active and (last[who] == word.when or word.when > now - PAST_S):
            continue
        gone.append((key_, word.when, who))
    if gone or found.old_notices:
        with writing(state) as db:
            db.execute(
                "DELETE FROM desk_lines WHERE thread GLOB ? AND at <= ?",
                (NOTICED + LED + "*", now - KEPT_S),
            )
            if gone:
                local = {current((here, name)) for name in board.writers(db, now)}
                expired = [
                    (key_, at)
                    for key_, at, who in gone
                    if who not in local or last[who] != at and at <= now - PAST_S
                ]
                db.execute(
                    """DELETE FROM desk_heirs WHERE (old, at) IN
                              (SELECT value ->> 0, value ->> 1 FROM json_each(?))""",
                    (json.dumps(expired),),
                )


def above(state: Path, here: str, names: Collection[str], *, origins: Row | None = None, named: set[str] | None = None) -> set[str]:  # fmt: skip
    """These threads of this machine, and all others of it that are above somebody, also if they are settled by now."""
    found = world(state, here)
    if named is not None and not (found.trouble or found.unread or found.lost):
        named.update((line.key for line in found.lines), (ask.id for ask in found.asks))
    _expired(state, found, names)
    if origins is not None:
        origins.update(
            {
                name: data
                for (machine, name), data in found.origins.items()
                if machine == here
            }
        )
    todo = [(here, name) for name in names]
    todo += [lead for who, lead in found.led.items() if who[0] != here]
    todo += [one.original or one.lead for one in (*found.lines, *found.asks)]
    todo += [to for _, _, to in found.past]
    todo += [who for _, old, new in found.heirs for who in (old, new)]
    todo += [who for x in found.words for who in (x.writer, x.lead, x.previous)]
    seen: set[Address] = set()
    while todo:
        if (who := todo.pop()) not in seen:
            seen.add(who)
            todo += [found.led[who]] if who in found.led else []
    return {name for machine, name in seen if machine == here}


def about(mine: Address) -> tuple[str, Address | None]:
    """What this thread is called, and who gave it its work. Nobody, if a person has begun it."""
    title, lead = begun([mine[1]]).get(mine[1], ("", None))
    return title, lead


def state_of(world_: World, who: Address) -> str:
    """How a thread is, as every list has it: on this machine as it is now, elsewhere as of the last exchange. T3's own word
    for its last turn says nothing of a person that the thread waits for. A thread that somebody has settled can still have a
    turn, and no list has it."""
    if who[0] == world_.here and not world_.fresh:
        from harness_core import who_hears

        who_hears.fresh(world_)
    if who in world_.moving:
        return threads.WAITS
    if who in world_.states:
        return world_.states[who]
    if who in world_.rested:
        return world_.rested[who]
    if who[0] == world_.here:
        with suppress(HarnessError), _t3() as db:
            row = db.execute(_STATE, (who[1],)).fetchone()
            return str(row[0]) if row else ""
    return ""


def closed(world_: World, some: Collection[Address]) -> dict[Address, str]:
    """The same of all threads of this machine among these that no list has, in one question. The others aren't in it."""
    if not world_.fresh:
        from harness_core import who_hears

        who_hears.fresh(world_)
    known = (world_.moving, world_.states, world_.rested)
    ids = sorted(who[1] for who in some if who[0] == world_.here and not any(who in one for one in known))  # fmt: skip
    found = {(world_.here, id_): "" for id_ in ids}
    with suppress(HarnessError), _t3() as db:
        for id_, state in db.execute(_CLOSED, (json.dumps(ids),)) if ids else ():
            found[world_.here, id_] = str(state or "")
    return found


def held(world_: World, who: Address) -> str:
    """Why nobody writes to a thread now, as the rest of a sentence about it. Empty if somebody can. All that is said here
    lies on a desk already, and T3 would refuse a message, or begin a turn that keeps the thread here or passes over the
    question."""
    from harness_core import who_hears

    if (state := state_of(world_, who)) != threads.WAITS:
        why = "" if state in WORKS else who_hears.shut(world_, who)
        return why and f"gets no message now. {why}. So send nothing."
    when = "waits for a person right now"
    if who[0] != world_.here:
        when = "waited for a person when this machine last heard of them"
    return f"{when}, and reads it once they go on. So send nothing."


def unit_of(title: str) -> str:
    """The name in front of a title, as people call the unit: ``COMBINED CHECK, no command loses …`` is COMBINED CHECK."""
    short = title.split(" · ")[0].split(", ")[0].split(": ")[0].strip()
    return threads.one_line(short, 60)


def clean(
    text: str, what: str, most: int = LETTERS, more: str = "", *, literal: bool = False
) -> str:
    """One line that may go to all machines. `more` says where the rest belongs, which each command knows for itself. All that
    is wrong with it is said at once, so nobody comes back for each. Only what clearly is a password or a key is refused: "A
    wrong password is refused" is an ordinary sentence here."""
    from harness_core import credential_text

    said = text if literal else threads.one_line(text, len(text) + 1)
    if not said.strip():
        raise No("desk_empty", f"Say {what} in a few words.")
    wrong: list[No] = []
    if any(found.sure for found in credential_text.find(said)):
        wrong.append(No("desk_secret", f"This looks like a password or a key, in {what}. It goes to other machines, so leave it out."))  # fmt: skip
    if literal and not text.isprintable():
        wrong.append(No("desk_multiline", f"Keep {what} on one printable line."))
    if len(said) > most:
        wrong.append(No("desk_too_long", f"Keep {what} to {most} letters, it has {len(said)}. {more}".strip()))  # fmt: skip
    if wrong:
        raise No(wrong[0].code, "\n".join(one.said for one in wrong))
    return said


def address(machine: str, thread: str) -> Address:
    """One that somebody has typed. A space or a new line often comes along with it."""
    found = machine.strip(), thread.strip()
    if not all(map(_ID.fullmatch, found)):
        raise No("desk_no_such_thread", f"{threads.one_line(' '.join(found), 120)} is no thread: name it with its ID, as in the address of a message.")  # fmt: skip
    return found


def tell_each(state: Path, world_: World, now: float, by: str, said: Mapping[Address, dict[str, tuple[str, float]]]) -> bool:  # fmt: skip
    """Replace this writer's lines together. Retry if somebody has changed them since the look."""
    before: defaultdict[str, Row] = defaultdict(dict)
    for line in world_.lines:
        if line.sender[0] == world_.here and line.sender[1].startswith(by):
            before[line.sender[1]][line.unit] = line.text, line.at
    new = {by + key(*to): (to, {unit: (threads.one_line(text, LETTERS), at) for unit, (text, at) in its.items()}) for to, its in said.items()}  # fmt: skip
    if before != {name: its for name, (_, its) in new.items()}:
        with writing(state) as db:
            current: defaultdict[str, Row] = defaultdict(dict)
            for sender, unit, text, at in db.execute(
                "SELECT thread, unit, text, at FROM desk_lines WHERE thread GLOB ?",
                (by + "*",),
            ):
                current[sender][unit] = text, at
            if current != before:
                return False
            _reports(db, before.keys() | new.keys(), new)
        spread(state, now)
    return True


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
    asked: str = "",
    seen: str = "",
    different: str = "",
    branch: str = "",
    tip: str = "",
    ticket: str = "",
    file: str = "",
    asks: Mapping[str, tuple[str, str]] | None = None,
    wait: float = 5,
    naming: World | None = None,
    directed: bool | None = None,
) -> list[str]:
    """Put the state of a unit in the place of the last one, and add what cannot wait. Returns the IDs of that. A hook has to say
    how long it may `wait` for the store.

    What is open from before stays open. A newer state says nothing about it. A question that is `directed` is for this very one, also if
    the report beside it names a lead."""
    thread, to = mine[1], "\t".join(lead)
    ids: list[str] = []
    route = "" if directed is None else ONCE if directed else FOLLOW
    report = FOLLOW if naming else route
    place = unit + NOTE * (report == ONCE and not ready)
    with writing(state, wait) as db:
        if naming:
            leads_now(db, naming, naming.now(lead), [mine], now)
        if text:
            columns = {row[1] for row in db.execute("PRAGMA table_info(desk_lines)")}
            for name in ("asked", "seen", "different", "route", "ticket"):
                if name not in columns:
                    db.execute(f"ALTER TABLE desk_lines ADD COLUMN {name} TEXT NOT NULL DEFAULT ''")  # fmt: skip
            if "said" not in columns:
                db.execute("ALTER TABLE desk_lines ADD COLUMN said REAL NOT NULL DEFAULT 0")  # fmt: skip
            db.execute(
                "INSERT OR REPLACE INTO desk_lines "
                "(thread, unit, lead, ready, text, unchecked, branch, tip, file, at, asked, seen, different, route, said, ticket) "
                "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    thread,
                    place,
                    to,
                    int(ready),
                    text,
                    unchecked,
                    branch,
                    tip,
                    file,
                    now,
                    asked,
                    seen,
                    different,
                    report,
                    now,
                    ticket,
                ),  # fmt: skip
            )
        for kind, (what, meanwhile) in (asks or {}).items():
            ids.append(id_ := token_hex(3))
            # harness: allow-loop-io three kinds at most, in one transaction
            db.execute(
                "INSERT INTO desk_asks(id, thread, unit, lead, kind, text, meanwhile, at, over) VALUES(?, ?, ?, ?, ?, ?, ?, ?, 0)",
                (id_, thread, unit, to, kind, what, meanwhile, now),
            )
        kinds = [(place, report or ("ready" if ready else "report"))] if text else []
        kinds += [(unit, f"{route}:{id_}") for id_ in ids] if route else [(unit, kind) for kind in asks or {}]  # fmt: skip
        db.executemany(
            "INSERT INTO desk_past(at, thread, unit, lead, kind) VALUES(?, ?, ?, ?, ?)",
            [(now, thread, about, to, kind) for about, kind in kinds],
        )
        db.execute(
            "DELETE FROM desk_past WHERE at < ? AND (at < ? OR instr(kind, ':') = 0)",
            (now - 3 * KEPT_S, now - PAST_S),
        )
        db.execute(
            "DELETE FROM desk_lines WHERE at < ? AND (thread NOT GLOB ? OR thread GLOB ?)",
            (now - KEPT_S, NOTICED + "*", NOTICED + LED + "*"),
        )
        db.execute("DELETE FROM desk_asks WHERE at < ?", (now - PAST_S,))
    return ids


def reports(db: sqlite3.Connection, sender: str, lead: Address | None, lines: Mapping[str, tuple[str, float]]) -> None:  # fmt: skip
    """All current reports of one automatic writer. It has no turn to finish, commit or history of leads.
    Keep the original time for a change that doesn't warrant telling the lead again."""
    _reports(db, [sender], {sender: (lead, lines)} if lead and lines else {})


def _reports(db: sqlite3.Connection, senders: Collection[str], current: Mapping[str, tuple[Address, Mapping[str, tuple[str, float]]]]) -> None:  # fmt: skip
    """Replace the lines together, however many desks they belong to."""
    db.execute("DELETE FROM desk_lines WHERE thread IN (SELECT value FROM json_each(?))", (json.dumps([*senders]),))  # fmt: skip
    if current:
        rows = [(sender, unit, "\t".join(lead), text, at) for sender, (lead, lines) in current.items() for unit, (text, at) in lines.items()]  # fmt: skip
        db.execute(
            """INSERT INTO desk_lines(thread, unit, lead, ready, text, unchecked, branch, tip, file, at)
               SELECT value ->> 0, value ->> 1, value ->> 2, 0, value ->> 3, '', '', '', '', value ->> 4 FROM json_each(?)""",
            (json.dumps(rows),),
        )


def renew(state: Path, thread: str, unit: str, tip: str, lead: Address, now: float, wait: float = 5) -> None:  # fmt: skip
    """Refresh a hand-in on the desk that now owns the reading. Advancing only its time would undo a change of lead."""
    with writing(state, wait) as db:
        ask = "UPDATE desk_lines SET at = ?, lead = ? WHERE thread = ? AND unit = ? AND tip = ? AND ready"
        db.execute(ask, (now, "\t".join(lead), thread, unit, tip))


def close(state: Path, world_: World, mine: Address, id_: str, now: float) -> None:
    """Whoever has said it takes it back: it is answered, or it no longer holds. If it was said before this thread moved, only a
    mark takes it back: nobody writes into the store of another machine. Nobody has answered it then, so nobody is told that."""
    _, asks = world_.said_by(mine)
    found = next((ask for ask in asks if ask.id == id_ and world_.open(ask)), None)
    if not found:
        raise No(
            "desk_not_yours",
            f"Nothing open of yours is called {id_}. `harness desk` shows what is.",
        )
    if found.sender != mine:
        _set(state, [(id_, found.at, found.at, "", now)])
        tell(state, mine[1], [f"answered:{id_}"], now)
        return
    with writing(state) as db:
        db.execute("UPDATE desk_asks SET over = ? WHERE id = ?", (now, id_))


type _Row = tuple[str, float, float, str, float]


def _put(db: sqlite3.Connection, rows: Collection[_Row]) -> None:
    """Whoever reads what is over already changes nothing. `seen` says there who has looked last at what runs, and no reader has."""
    db.execute(
        """INSERT INTO desk_marks(what, seen, over, said, first, at)
           SELECT value ->> 0, value ->> 1, value ->> 2, value ->> 3, value ->> 4, value ->> 4
           FROM json_each(?) WHERE true ON CONFLICT(what) DO UPDATE SET
           first = CASE WHEN seen < excluded.seen THEN excluded.first ELSE first END,
           said = CASE WHEN excluded.over > 0 THEN excluded.said ELSE said END,
           seen = CASE WHEN excluded.over > 0 THEN excluded.seen ELSE max(seen, excluded.seen) END,
           over = max(over, excluded.over), at = excluded.at
           WHERE excluded.over > 0 OR excluded.seen > over""",
        (json.dumps(list(rows)),),
    )
    old = max(row[4] for row in rows) - PAST_S - OVER_S
    db.execute("DELETE FROM desk_marks WHERE at < ?", (old,))


def _set(state: Path, rows: Collection[_Row], wait: float = 5) -> None:
    """Note what was read or taken. What was read once keeps the time of the first time."""
    if rows:
        with writing(state, wait) as db:
            _put(db, rows)


def note(state: Path, names: Collection[str], now: float, wait: float = 5) -> None:
    """A mark of whoever wants to know on all machines that something has been done."""
    _set(state, [(name, now, 0.0, "", now) for name in names], wait)


def open_ask(world_: World, lead: Address, id_: str) -> Ask:
    found = next((ask for ask in world_.of(lead)[1] if ask.id == id_), None)
    if not found and not world_.mark(id_).over and id_ not in {ask.id for ask in world_.asks}:  # fmt: skip
        found = _in_message(world_, lead, id_)
    if not found:
        raise No("desk_not_open", f"Nothing on your desk that is open is called {id_}, and no message to you today names it. `harness desk` shows what is.")  # fmt: skip
    return found


def _in_message(world_: World, lead: Address, id_: str) -> Ask | None:
    """A question that has come as a message and isn't on the desk yet. T3 brings a message to another machine at once, and the list of
    what lies there follows when that machine lets itself be asked, which takes minutes while it is busy. The clock of the other
    machine says when it was asked, and may be ahead of this one."""
    if lead[0] != world_.here or not lead[1] or not re.fullmatch(r"[0-9a-f]{6}", id_):
        return None
    begin = datetime.fromtimestamp(time.time() - _ASKED_S, UTC).isoformat()[:19]
    with _t3() as db:
        row = db.execute(_ASKED, (lead[1], begin, f"desk answer {id_}")).fetchone()
    if not row:
        return None
    text, machine, far, near, title = json.loads(row[1])
    sender = machine or world_.here, far or near or ""
    unit = unit_of(title or world_.titles.get(sender, ("",))[0]) or "Whoever asked"
    said = threads.one_line(text.partition(f"(harness desk answer {id_})")[0], 300)
    return Ask(id_, sender, unit, lead, WORD, said, "", time.time() + _APART_S, 0, _seconds(row[0]))  # fmt: skip


def ours(ask: Ask) -> bool:
    """Whether the harness has said it itself. Then no thread stands behind it that could read an answer."""
    return not is_thread(ask.sender)


def is_thread(who: Address) -> bool:
    """Whether this is a thread, and not a part of the harness that speaks in its own name."""
    return bool(_THREAD.match(who[1]))


_OWN: Final = "own:"


def _itself(line: Line) -> str:
    return f"{_OWN}{line.key}.{line.tip}"


def made(state: Path, line: Line, repo: str, sure: bool, now: float) -> None:
    """Note in which repository this commit was not published yet when it was handed in, or nothing if it was. Only if it is `sure` that
    whoever hands it in has made it, nobody has to read it before it leaves the desk."""
    _set(state, [(_itself(line), now, 0.0 if sure else now, repo, now)])


def repo_of(world_: World, line: Line) -> str:
    """The repository in which it was handed in, as `made` has noted it."""
    return world_.mark(_itself(line)).said


def landed(state: Path, lines: Collection[Line], now: float) -> None:
    """These are on the main line of a project in which nobody has to put them there. Whether they run is seen later (`went_live`)."""
    _set(state, [(x.key, 0.0, x.at, LANDED, now) for x in lines])


def went_live(state: Path, repos: Mapping[str, Row], seen: Row, now: float) -> Row:
    """Take a hand-in off the desk once every commit of it is on the published line of its repository, as it is or put together anew, and
    say whether it runs. `repos` says what each is called and where its lines stand. A hand-in is asked about again only when they have
    moved or another version runs, and `seen` is what this returned the last time. What was said here of a version goes with the next one.

    A commit of the line itself, of which nobody has noted that it was new, says something else than that it is ready to go there. Where the
    landing brings what is handed in onto the line, it knows as which commit, and nobody guesses."""
    from harness_core import landing, older_git, parity, running, who_has

    found = world(state, threads.machine())
    waits: defaultdict[str, dict[str, Line]] = defaultdict(dict)
    all_ = [about["id"] for about in repos.values()]
    lands = landing.by_itself(state, all_)
    for x in found.lines:
        its, mark = found.mark(_itself(x)), found.mark(x.key)
        sure = its.said and its.seen > its.over
        waiting = mark.over < x.at or mark.said in (RUNS if sure else (LANDED,))
        if x.ready and x.tip and waiting and (sure or mark.over >= x.at or found.read(x)):  # fmt: skip
            for id_ in [its.said] if its.said else found.repos.get(found.now(x.sender)) or all_:  # fmt: skip
                waits[id_][x.short] = x
    now_: Row = {}
    gone: list[str] = []
    for git, about in repos.items():
        mine, part = waits.get(about["id"], {}), f"live.{about['id'][:16]}."
        said_ = [x for x in found.asks if x.sender[0] == found.here and x.sender[1].startswith(part) and not x.over]  # fmt: skip
        repo = Path(git).parent if Path(git).name == ".git" else Path(git)
        runs = running.of(state, repo, older_git.Version("")) if mine or said_ else None  # fmt: skip
        gone += [x.id for x in said_ if runs and runs.versions and x.when < runs.versions[-1][1]]  # fmt: skip
        came = cast(dict[str, str], lands.get(about["id"], {}).get("came_as", {}))
        begins = lands.get(about["id"], {}).get("since", math.inf)
        now_[git] = [[*about["lines"], *([runs.tip] if runs and runs.sees else []), *[*came.values()][-1:]], sorted(mine)]  # fmt: skip
        at, known = seen.get(git, ([], []))
        new = [mine[id_] for id_ in (mine.keys() if at != now_[git][0] else mine.keys() - {*known})]  # fmt: skip
        full = dict(zip(new, who_has.commits_of(repo, [x.tip for x in new]), strict=True)) if new else {}  # fmt: skip
        if not runs or not any(full.values()) or not (live := older_git.version(repo).tip):  # fmt: skip
            continue
        itself = {*parity.read(repo, "rev-list", "--first-parent", live).decode().split()}  # fmt: skip
        said_new = {x for x in full if found.mark(_itself(x)).said}
        squashed = [oid for oid in full.values() if came.get(oid)]
        here = dict(zip(squashed, who_has.commits_of(repo, [came[oid] for oid in squashed]), strict=True)) if squashed else {}  # fmt: skip
        full = {x: here.get(oid) or oid for x, oid in full.items() if x in said_new or oid not in itself}  # fmt: skip
        tips = {*full.values()} - {""}
        known_ = {oid for x, oid in full.items() if x.said >= begins}
        sees, version = bool(runs.tip) or not runs.sees, runs.tip or live
        on = _on(repo, tips, live, now, known_)
        there = on if version == live else _on(repo, on, version, now, known_)
        there = {oid for oid in there if not running.taken_back(repo, oid, version)}
        back = {oid for oid in on - there if running.taken_back(repo, oid, live)}
        rows, when = list[_Row](), running.looked(runs, live)
        for x, oid in full.items():
            mark = found.mark(x.key)
            before = mark.said if mark.over >= x.at else ""
            said = LIVE if sees and oid in there else BACK if oid in back else LANDED if oid in on else ""  # fmt: skip
            if said and said != before and (when >= mark.seen if before else said != BACK):  # fmt: skip
                rows.append((x.key, when, x.at, said, now))
        _set(state, rows)
    if gone:
        with writing(state) as db:
            db.execute("UPDATE desk_asks SET over = ? WHERE id IN (SELECT value FROM json_each(?))", (now, json.dumps(gone)))  # fmt: skip
    return now_


def _on(repo: Path, tips: Collection[str], line: str, now: float, known: Collection[str] = ()) -> set[str]:  # fmt: skip
    """Which of these pieces are on this line, as they are, as the same change or put together anew. Then of each commit at least half the
    lines that were new with it stand there, or stood there when it came in under its old name. In doubt a piece isn't: if one commit adds
    nothing that can be looked for, if anything of a small one is missing, or if all of it is only a few lines. Whatever is `known`, because
    somebody notes what goes onto the line, is never compared like that."""
    from harness_core import older_git, own_changes, parity

    above = parity.outside(repo, tips, [line])
    own: dict[str, set[str]] = {}
    for tip in {*tips} & above.keys():
        under, todo = set[str](), [tip]
        while todo:
            if (one := todo.pop()) in above and one not in under:
                under.add(one)
                todo += above[one]
        own[tip] = {one for one in under if len(above[one]) < 2}
    if not own:
        return {*tips}
    mine = {one for tip, its in own.items() if tip not in known and len(its) <= _LONG for one in its}  # fmt: skip
    came = own_changes.copies(repo, [line], now)
    names = {one: came[x.key] for one, x in own_changes.left(repo, mine).items() if x.key in came}  # fmt: skip
    pairs = {(one, line) for one in mine} | {*names.items()}
    has = older_git.stands_there(repo, pairs, without=older_git.deleted(repo, line, _DAYS))  # fmt: skip
    there = {one for (one, _), (n, many) in has.items() if (2 * n >= many if many >= _FEW else n == many)}  # fmt: skip
    anew = {tip for tip, its in own.items() if tip not in known and its and its <= there and sum(has[one, line][1] for one in its) >= 2 * _FEW}  # fmt: skip
    return {*tips} - own.keys() | anew | parity.patch_matches(repo, line, own.keys() - anew)  # fmt: skip


_FEW, _DAYS, _LONG = 5, 30, 100
"""So few lines prove nothing by themselves. So far back it is looked for files that the line has given up, which count for nothing. And a
piece with more commits than this isn't looked through."""


def answer(state: Path, world_: World, lead: Address, id_: str, text: str, now: float) -> Ask:  # fmt: skip
    found = open_ask(world_, lead, id_)
    _set(state, [(id_, found.at, found.at, text, now)])
    return found


def take(state: Path, world_: World, lead: Address, names: Collection[str], now: float) -> tuple[list[Line], list[str]]:  # fmt: skip
    """These lines are dealt with, and which names no line has. The next state of the unit comes back by itself."""
    lines = [line for line in world_.latest(lead) if not world_.dealt(line)]
    found = [line for line in lines if line.unit in names or line.key in names]
    lost = sorted(set(names) - {line.unit for line in found} - {x.key for x in found})
    if not found:
        raise No("desk_no_line", f"No line on your desk is called {', '.join(lost)}. `harness desk` shows them.")  # fmt: skip
    rows = [(line.key, line.at, line.at, "", now) for line in found]
    rows += [
        (f"taken:{x.key}", x.at, x.at, "", now)
        for x in found
        if x.sender[1].startswith(NOTICED)
    ]
    _set(state, rows)
    return found, lost


def seen(
    state: Path,
    lead: Address,
    lines: Collection[Line],
    asks: Collection[Ask],
    now: float,
) -> None:
    """Somebody has read these. Whoever says it leaves out what was read before."""
    done = _Shown()
    done.read(lead, lines, asks, now)
    done.write(state, now)


@dataclass
class _Shown:
    """What is noted once all of a text is there, and in one go. A hook that runs out of time throws its text away, and then
    nothing of it may count as read."""

    rows: list[_Row] = field(default_factory=list[_Row])
    told: list[tuple[str, str]] = field(default_factory=list[tuple[str, str]])
    began: set[str] = field(default_factory=set[str])

    def read(self, lead: Address, lines: Collection[Line], asks: Collection[Ask], now: float) -> None:  # fmt: skip
        both = (*lines, *asks)
        names = [*(one.key for one in lines), *(one.id for one in asks)]
        self.rows += [(name, one.at, 0.0, "", now) for name, one in zip(names, both, strict=True)]  # fmt: skip
        self.rows += [(read_by(one, lead), one.at, 0.0, "", now) for one in both]
        self.began |= {lead[1]} if both else set()

    def tell(self, thread: str, what: Collection[str]) -> None:
        self.told += [(thread, one) for one in what]

    def write(self, state: Path, now: float, wait: float = 5) -> None:
        """What is noted has to come out as text, even if the time is up in this moment."""
        if not self.rows and not self.told:
            return
        with writing(state, wait) as db:
            if self.rows:
                _put(db, self.rows)
                add = "INSERT OR IGNORE INTO desk_began(thread, at) VALUES(?, ?)"
                db.executemany(add, [(lead, now) for lead in self.began])
            _tell(db, self.told, now)
        if self.rows:
            with suppress(migration_view.Late):
                spread(state, now)


def is_project(who: Address) -> bool:
    return who[0] == PART and who[1] not in PARTS


def project_there(mine: Address, now: float) -> tuple[str, set[str], list[str]]:
    """The project of this thread, or of the folder in which somebody calls it, by its name in T3, with its repositories and the folders
    of those that can't be read. What it only has a link to belongs to another one."""
    from harness_core import own_changes, parity

    look = threads.look(now)
    one = next((one for one in look.threads if one.id == mine[1]), None) if look else None  # fmt: skip
    root = Path(one.root) if one and one.root else Path.cwd()
    inside = [repo for repo, _ in own_changes.checkouts(root)]
    named, broken = parity.apart(inside, own_changes.identity)
    repos = {*named.values()} - {""}
    unread = [threads.one_line(str(repo), 200) for repo in broken]
    if not repos:
        why = f"{', '.join(unread)} can't be read" if unread else f"{root} has no repository with a commit"  # fmt: skip
        raise No("desk_no_repository", f"{why}, so no other machine would know which project that is.")  # fmt: skip
    return one.project if one else root.name, repos, unread


def leads(state: Path, world_: World, mine: Address, parts: Collection[str], now: float) -> set[Address]:  # fmt: skip
    """From now on this thread leads all of this: a project, or a part of the harness. Returns who did until now. Their own desk stays
    theirs, and only what is about the whole goes along."""
    its = [(PART, one) for one in parts]
    had = {who for one in its if (who := world_.now(one)) != one}
    if had == {mine} and all(world_.now(one) == mine for one in its):
        raise No("desk_yours", "You lead that already.")
    with writing(state) as db:
        db.executemany("INSERT OR REPLACE INTO desk_heirs(old, new, at) VALUES(?, ?, ?)", [("\t".join(one), "\t".join(mine), now) for one in its])  # fmt: skip
    return had - {mine}


def take_over(state: Path, world_: World, mine: Address, old: Address, now: float) -> bool:  # fmt: skip
    """From now on this thread leads in the place of another one. All that lies on its desk is here then, and what agents
    say to it comes here. False, if nobody here can say whether there is such a thread: on another machine it may be settled
    already, and its writers still work. Whoever leads again can be told anew that somebody else does."""
    if (old := world_.now(old)) == mine:
        raise No("desk_yours", "That is your own desk already.")
    known = old in world_.states or any(world_.of(old))
    if old[0] == mine[0] and not known and not (known := bool(about(old)[0])):
        raise No("desk_no_such_thread", f"No thread {old[1]} is known here. Check its ID, and name its machine with --at.")  # fmt: skip
    if not known and old[0] not in world_.machines:
        raise No("desk_no_such_thread", f"No machine {old[0]} is known here. --at takes the ID of its environment, as in the address of a message.")  # fmt: skip
    with writing(state) as db:
        db.execute(
            "INSERT OR REPLACE INTO desk_heirs(old, new, at) VALUES(?, ?, ?)",
            ("\t".join(old), "\t".join(mine), now),
        )
        db.execute("DELETE FROM desk_told WHERE thread = ? AND what LIKE 'heir:%'", (mine[1],))  # fmt: skip
    return known


def leads_now(db: sqlite3.Connection, world_: World, lead: Address, which: Collection[Address], now: float) -> dict[Address, list[str]]:  # fmt: skip
    """This one leads these threads from now on, by somebody's word. Returns who has led them until now, and what they are called.
    Each of those reads it once.

    Somebody else can have chosen since `world_` was read. So the store is looked at once more before anything is written, and T3 isn't
    asked while it is open. A thread that is new since then can be the other end of a move. There is one row for each writer and lead:
    the same choice again keeps who led before."""
    from harness_core import who_hears

    if (heir := world_.now(lead)) != lead:
        raise No("desk_heir", heir_of(lead, heir))
    selected = dict.fromkeys(threads.follow(world_.moves, who) for who in which)
    seen, heirs = set(world_.words), set(world_.heirs)
    above_: set[Address] = set()
    up: Address | None = lead
    while up and up not in above_:
        above_.add(up)
        up = who_hears.leads(world_, up)
    if above_.intersection(selected):
        raise No("desk_cycle", "A writer cannot lead themselves or their own lead.")
    if any(
        word.when >= now and threads.follow(world_.moves, word.writer) in selected
        for word in seen
    ):
        raise No(
            "desk_changed",
            "A recorded assignment is as new as this one or newer. Check the clock and look again.",
        )
    related = above_ | selected.keys()
    confirmed = False
    for old_, new_, at in db.execute("SELECT old, new, at FROM desk_heirs"):
        if old_.startswith(LED):
            current = _assignment(old_, new_, at)
            writer = threads.follow(world_.moves, current.writer)
            if (
                len(selected) == 1
                and current.writer in selected
                and current.lead == lead
                and who_hears.new_subject(world_, writer)
                and who_hears.leads(world_, writer) == lead
            ):
                confirmed = True
                continue
            changed = current not in seen and (
                writer in related
                or writer not in world_.states
                or world_.now(current.lead) in selected
            )
        else:
            changed = (
                at,
                neighbours.address(old_),
                neighbours.address(new_),
            ) not in heirs
        if changed:
            raise No(
                "desk_changed",
                "A desk has changed since this look. Look at the list again.",
            )
    if confirmed:
        return {}
    before: defaultdict[Address, list[str]] = defaultdict(list)
    prefix, to = LED + key(*lead) + "\t", LED + "\t".join(lead)
    rows: list[tuple[str, str]] = []
    open_ = world_.unfinished()
    for who in selected:
        line = open_.get(who) or world_.last_line.get(who)
        old = who_hears.leads(world_, who) or (world_.now(line.lead) if line and line.lead[1] and line.route != ONCE else None)  # fmt: skip
        if old and old != lead:
            before[old].append(unit_of(world_.titles.get(who, ("", 0))[0]) or (line.unit if line else who[1]))  # fmt: skip
        rows.append((prefix + "\t".join(who), to + ("\t" + "\t".join(old) if old and old != lead else "")))  # fmt: skip
    called = unit_of(world_.titles.get(lead, ("", 0))[0]) or lead[1]
    changed = db.execute(
        """INSERT INTO desk_heirs(old, new, at) SELECT value ->> 0, value ->> 1, ? FROM json_each(?) WHERE true
           ON CONFLICT(old) DO UPDATE SET at = excluded.at,
             new = CASE WHEN excluded.new <> ? THEN excluded.new ELSE new END WHERE excluded.at > at""",
        (now, json.dumps(rows), to),
    )
    if changed.rowcount != len(rows):
        raise No(
            "desk_changed",
            "Another lead has just taken a thread. Look at the list again.",
        )
    db.execute("DELETE FROM desk_lines WHERE thread GLOB ? AND at < ?", (NOTICED + LED + "*", now - KEPT_S))  # fmt: skip
    notices: list[tuple[str, str, str]] = []
    batch = token_hex(8)
    for old, names in before.items():
        text = threads.one_line(f"{called} leads {len(names)} of your threads now: {', '.join(names)}", 200)  # fmt: skip
        text += ". What they say goes there. To have one back: `harness desk mine ID --yes`"  # fmt: skip
        notices.append((f"{NOTICED}{LED}{key(*old)}{batch}", "\t".join(old), text))
    db.execute(
        """INSERT OR REPLACE INTO desk_lines(thread, unit, lead, ready, text, unchecked, branch, tip, file, at)
           SELECT value ->> 0, 'WHO LEADS', value ->> 1, 0, value ->> 2, '', '', '', '', ? FROM json_each(?)""",
        (now, json.dumps(notices)),
    )
    return before


def claims(asked: str, seen: str, unchecked: str, different: str) -> list[str]:
    """What a writer says when handing in. Older lines name only what was unchecked."""
    left = "Not done" if asked or seen or different else "Not checked"
    return [
        f"{label}: {text}"
        for label, text in (
            ("Asked", asked),
            ("Seen", seen),
            (left, unchecked),
            ("Different from the order", different),
        )
        if text
    ]


def shown(line: Line, now: float, note: str = "") -> str:
    """`note` is what became of the commit since."""
    where = "".join(f" · {x}" for x in [f"{line.branch} {line.tip[:12]}".strip()] if x)
    said = "".join(f" · {one}" for one in claims(line.asked, line.seen, line.unchecked, line.different))  # fmt: skip
    file = f" · more: {line.file}" if line.file else ""
    word = "ready" if line.ready else "report"
    read = f" · {note}" if note else ""
    return f"{word} · {line.unit}{where}{read} · {since(now - line.when)} ago · {line.text}{said}{file}"


NOTHING: Final = re.compile(r"(?:nothing|none|no)\b[\s.]*$", re.I)


def differs(line: Line) -> str:
    """What a hand-in leaves out of its order or does differently, or nothing."""
    return "".join(
        f" · {label}: {threads.one_line(text, 140)}"
        for label, text in (("Not done", line.unchecked), ("Different", line.different))
        if text and not NOTHING.match(text)
    )


def brief(line: Line, now: float, note: str = "") -> str:
    """The same for whoever leads, half as long: what is ready, how it was read, and what is missing or different. What was asked for
    and what was seen stand on the desk."""
    where = "".join(f" · {x}" for x in [f"{line.branch} {line.tip[:12]}".strip()] if x)
    file = f" · more: {line.file}" if line.file else ""
    word = "ready" if line.ready else "report"
    read = f" · {note}" if note else ""
    return f"{word} · {line.unit}{where}{read} · {since(now - line.when)} ago · {threads.one_line(line.text, 180)}{differs(line)}{file}"


def _ways(ask: Ask) -> tuple[str, ...]:
    """The names of the providers. Each way is INSTANCE/MODEL OPTION…."""
    from harness_core.goes_on import NAMES

    return tuple(sorted({NAMES.get(way.partition("/")[0], way.partition("/")[0]) for way in ask.ways}))  # fmt: skip


def _all_the_same(text: str, *asks: Ask) -> str:
    """Only where the machine of all of them knows that call."""
    from harness_core import goes_on

    return goes_on.all_the_same(text, *dict.fromkeys(ask.id for ask in asks)) if all(ask.word for ask in asks) else ""  # fmt: skip


def asked(world_: World, ask: Ask, now: float, *, answers: bool = True) -> str:
    if ask.called:
        ask = ask._replace(text=f"{ask.text} (a newer harness calls this “{ask.called}”)")  # fmt: skip
    state = world_.states.get(ask.sender, "")
    ago, way = since(now - ask.when), neighbours.send(*ask.sender, state)
    if ask.kind == RESTS:
        last = f' Its last words: "{ask.text}"' if ask.text else ""
        return f"{ask.unit} RESTS since {ago}, nothing will wake it, and it hasn't answered its last order, from {clock(ask.at)}.{last} If it is to go on: {way}"
    if ask.kind == WENT:
        return f"{ask.unit} {ask.text}. There is nothing to do."
    if ask.kind == LIMIT and ask.meanwhile == AGAIN:
        return f"{ask.unit} IS STUCK since {clock(ask.at)}: {ask.text}, and there is room again by now. A message wakes it: {way}"
    if ask.kind == LIMIT and (said_ := _unanswered(world_, ask)):
        return f"{ask.unit} IS STUCK since {clock(ask.at)}: {said_}."
    if ask.kind == LIMIT and ask.ways:
        from harness_core import goes_on

        how = f": {goes_on.one_answer(_ways(ask), ask.id)}" if ask.word else f", but {goes_on.older(ask.sender)}"  # fmt: skip
        return f"{ask.unit} IS STUCK since {clock(ask.at)}: {ask.text}. You know who wrote it, so you can let it go on now with a provider that has not written what it reads{how}.{goes_on.NOT_CODEX if 'Codex' in _ways(ask) else ''}"
    if ask.kind == LIMIT and ask.meanwhile == ITSELF:
        return f"{ask.unit} IS STUCK since {clock(ask.at)}: {ask.text}. A message only fails too.{_all_the_same(ask.text, ask)}"
    if ask.kind == LIMIT:
        return f"{ask.unit} IS STUCK since {clock(ask.at)}: {ask.text}. A message only fails too, until there is room or another account takes over.{_all_the_same(ask.text, ask)}"
    if ask.kind == STOPPED:
        return f"{ask.unit} IS STUCK, {ago} ago: {ask.text}. A message wakes it: {way}"
    from harness_core import who_hears

    until = f" · until then: {ask.meanwhile}" if ask.meanwhile else ""
    until += f" · {why}" if (why := who_hears.instead(world_, ask)) else ""
    way = f' -> `harness desk answer {ask.id} "..."`' if answers else ""
    return f"{ask.unit} {KINDS[ask.kind]}, {since(now - ask.when)} ago: {ask.text}{until}{way}"


GOES: Final = "goes:"


def goes(thread: str) -> str:
    """The mark with which a lead has said how a stopped thread goes on. By the thread, because its line can get another ID."""
    return f"{GOES}{key(thread, GOES)[:16]}"


def word(world_: World, ask: Ask, stood: float = 0) -> tuple[str, float]:
    """With which provider the lead has said that this thread goes on, and when. Nothing, if that was before it stood still. A
    harness from before named it by the ID of the line."""
    said_ = max((world_.mark(name) for name in (goes(ask.sender[1]), f"{GOES}{ask.id}")), key=lambda mark: mark.over)  # fmt: skip
    return (said_.said, said_.over) if said_.over > (stood or ask.at) else ("", 0.0)


def go_on(state: Path, world_: World, lead: Address, ids: Collection[str], instance: str, now: float) -> tuple[list[Ask], list[str]]:  # fmt: skip
    """These stopped threads go on with this provider. Their own machine starts them, at its pace. Returns also which can't, and
    why. The others go on all the same. It is also noted by the ID of the line, which is what a harness from before looks
    for."""
    found = [open_ask(world_, lead, id_) for id_ in dict.fromkeys(ids)]
    if other := [ask.id for ask in found if ask.kind != LIMIT]:
        raise No("desk_not_stopped", f"{', '.join(other)}: no thread whose account is empty. `harness desk` shows which are.")  # fmt: skip
    from harness_core.goes_on import older

    can = [ask for ask in found if ask.word]
    not_ = [f"{ask.unit}: {_A_PERSON if ask.word is False else older(ask.sender)}." for ask in found if not ask.word]  # fmt: skip
    if not can:
        raise No("desk_nobody_can", " ".join(not_))
    _set(state, [(name, now, now, instance, now) for ask in can for name in (goes(ask.sender[1]), f"{GOES}{ask.id}")])  # fmt: skip
    return can, not_


_A_PERSON: Final = "the harness doesn't let it go on, because a person has begun or stopped it, it waits for one, or it is a reader for whom the harness begins another one"  # fmt: skip


GATHER_S: Final = 120
GATHERED_S: Final = 300
"""When an account runs empty its threads stop one after the other. Their lead hears of all of them at once: when none has stopped
for two minutes, or five minutes after the first of them was due."""


def gathers(asks: Collection[Ask], now: float, due: Callable[[Ask], float]) -> float:
    """Until when more stopped threads of this lead are waited for. 0 if none of these is due yet."""
    stuck = [ask for ask in asks if ask.kind == LIMIT and ask.when <= now]
    first = min((due(ask) for ask in stuck), default=now + 1)
    return min(max(ask.when for ask in stuck) + GATHER_S, first + GATHERED_S) if first <= now else 0  # fmt: skip


def gathered(asks: Collection[Ask], now: float, due: Callable[[Ask], float]) -> list[Ask]:  # fmt: skip
    """What a lead hears of now. With the first stopped thread that is due come all the others that nobody lets go on."""
    until = gathers(asks, now, due)
    return [ask for ask in asks if (0 < until <= now and ask.when <= now if ask.kind == LIMIT else due(ask) <= now)]  # fmt: skip


def together(world_: World, asks: Sequence[Ask], now: float) -> dict[str, str]:
    """What stands on a desk for each of these. Threads that one empty account has stopped have one text for all of them."""
    groups: dict[tuple[str, str], list[Ask]] = {}
    for ask in asks:
        whose = ask.text.partition(" has no room left")[0]
        key_ = (LIMIT, whose) if ask.kind == LIMIT and ask.meanwhile != AGAIN else (WENT, "") if ask.kind == WENT else ("", ask.id)  # fmt: skip
        groups.setdefault(key_, []).append(ask)
    said: dict[str, str] = {}
    for (kind, whose), its in groups.items():
        one = {ask.sender for ask in its}
        if len(one) < 2:
            said |= {ask.id: asked(world_, ask, now) for ask in its}
        elif kind == WENT:
            text = "; ".join(dict.fromkeys(f"{ask.unit} {ask.text}" for ask in its))
            said |= dict.fromkeys((ask.id for ask in its), f"{len(one)} threads have gone on, and there is nothing to do: {text}.")  # fmt: skip
        else:
            said |= dict.fromkeys((ask.id for ask in its), _stuck(world_, whose, its))
    return {ask.id: said[ask.id] for ask in asks}


_NOTES: Final = re.compile(
    r"its lead has said [^,]+, (?:wh|for|with)[^,]+|[Ii]ts user has written to it at [^,]+"
)
"""What else a lead has to know of a thread that stands in one text with others."""


def _unanswered(world_: World, ask: Ask) -> str:
    """That its lead has said how it goes on, until its own machine has looked at that."""
    from harness_core.goes_on import NAMES, SAID

    said_, _ = word(world_, ask)
    name = NAMES.get(said_, said_)
    return f"you have said {name}, and its machine does that at its next look" if said_ and f"{SAID}{name}," not in ask.text else ""  # fmt: skip


def _stuck(world_: World, whose: str, asks: Sequence[Ask]) -> str:
    """One text for many threads that one empty account has stopped, with one answer for all. Whoever leads one and gave it its
    last work has it twice, and it counts once."""
    from harness_core.goes_on import NOT_CODEX, older, one_answer

    ways: dict[tuple[str, ...], list[Ask]] = {}
    whys: dict[str, list[Ask]] = {}
    old: list[Ask] = []
    until = ""
    for ask in {ask.id: ask for ask in asks}.values():
        why, dot, end = ask.text.partition(" has no room left")[2].partition(". It goes on by itself")  # fmt: skip
        why = why.removeprefix(", and ")
        until = until or f". They go on by themselves{end}"[: 400 * bool(dot)]
        if said_ := _unanswered(world_, ask):
            whys.setdefault(said_, []).append(ask)
        elif ask.ways and ask.word:
            ways.setdefault(_ways(ask), []).append(ask)
        elif ask.ways:
            old.append(ask)
        else:
            whys.setdefault(why or "they go on or wait by themselves", []).append(ask)  # fmt: skip

    def units(its: Sequence[Ask], notes: bool = False) -> str:
        said_ = {ask.id: _NOTES.findall(ask.text) if notes else [] for ask in its}
        return ", ".join(dict.fromkeys(f"{ask.unit}{f' ({"; ".join(said_[ask.id])})' if said_[ask.id] else ''}" for ask in its))  # fmt: skip

    many = len({ask.sender for ask in asks})
    out = [f"{many} THREADS ARE STUCK since {clock(min(ask.at for ask in asks))}: {whose} has no room left{until}. A message to one only fails too."]  # fmt: skip
    for names, its in ways.items():
        answer_ = one_answer(names, *dict.fromkeys(ask.id for ask in its))
        out.append(f"- These read what others wrote, and there is room with {' and '.join(names)}: {units(its, notes=True)}. One answer for all: {answer_}. Leave out the ID of each that would read what that provider has written.{NOT_CODEX if 'Codex' in names else ''}")  # fmt: skip
    if old:
        out.append(f"- {units(old, notes=True)}: a provider has room, but {older(*dict.fromkeys(ask.sender for ask in old))}.")  # fmt: skip
    out += [
        f"- {units(its)}: {why}.{_all_the_same(why, *its)}" for why, its in whys.items()
    ]
    return "\n".join(out)


def named(ask: Ask, now: float) -> str:
    """Only that it is there. `harness desk` has all of it."""
    return f"{ask.unit} {({**KINDS, **OUTSIDE})[ask.kind]}, {since(now - ask.when)} ago"


def message(world_: World, to: Address, text: str) -> str:
    """The call that brings a line to a thread, or that there is none now. ``auto`` also wakes one that rests, which ``steer``
    refuses. Whoever writes a sentence around it asks `held` first."""
    if why := held(world_, to):
        return f"nothing now, because it {why}"
    there = f'environmentId="{to[0]}", ' if to[0] != world_.here else ""
    return f'`t3_thread_send({there}threadId="{to[1]}", mode="auto", message={json.dumps(text, ensure_ascii=False)})`'


def lead_of(state: Path, world_: World, mine: Address) -> tuple[str, Address | None]:
    """What this thread is called, and who leads it, including what was known before a move. A partial picture can lack the
    history that a full one already has."""
    from harness_core import who_hears

    title, lead = about(mine)
    last = None if world_.past else last_lead(state, mine[1])
    return title, who_hears.default_lead(world_, mine, last, lead)


def _above(state: Path, world_: World, thread: str) -> set[Address] | None:
    """This thread, and whoever has given it its work, up to the first that a person has begun. None, if T3 can't say it."""
    found, who = set[Address](), (world_.here, thread)
    try:
        while thread and (who := world_.now(who)) not in found:
            found.add(who)
            if who[0] != world_.here or (up := lead_of(state, world_, who)[1]) in (
                None,
                NOBODY,
            ):
                break
            who = up
    except No:
        return None
    return found


def works_in(root: Path) -> set[str]:
    """The repositories of a folder, by the name that they have on every machine. One that can't be read is not among them: it stops
    whoever lands in it all by itself."""
    from harness_core import own_changes, parity

    with suppress(HarnessError, OSError):
        repos = [repo for repo, _ in own_changes.around(root)]
        return {*parity.apart(repos, own_changes.identity)[0].values()} - {""}
    return set()


def donts(state: Path, thread: str, root: Path | None = None) -> list[str]:
    """What somebody has asked not to do yet, or not to rely on. For whoever is about to land or to release.

    It counts whoever asks: what lies on the desk of this thread or of a lead above it, and what was said by anybody who
    works in the repositories of this folder. So a person at a shell hears it too, and whoever puts versions together.
    It never stops them, and it is never silent about something that it could not read. Rather one too many than one that is
    missing without a word. Whoever said it may be settled by now, and the lead still works there."""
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
        desks, repos = _above(state, found, thread), works_in(root or Path.cwd())
        said = [
            ask
            for ask in said
            if desks is None
            or desks & {found.now(ask.lead), found.hears(ask).whom}
            or any(
                repos & {*found.repos.get(found.now(who), ())}
                for who in (ask.sender, ask.lead)
            )
        ]
    told = [
        f"{ask.unit} says since {since(now - ask.when)}: {ask.text} (`harness desk`, {ask.id})"
        for ask in said
    ]
    return told + ([found.trouble] if found.trouble else [])


HEAD: Final = "On your desk, from agents and not from your user:"
_ALL: Final = "`harness desk` has all of it."


def _fits(texts: Collection[tuple[str, str]], room: int) -> tuple[list[str], set[str]]:
    """Those for which there is room, from the front, and whose they are. One that is too long keeps none of the others away."""
    out: list[str] = []
    names: set[str] = set()
    for name, text in texts:
        if len(text) >= room:
            continue
        room -= len(text) + 1
        out.append(text)
        names.add(name)
    return out, names


_REST: Final = "There is more: `harness desk`."
_ENOUGH: Final = 1500
"""With less room than this a long text rather waits for the next step than being cut."""


def _cut(text: str, room: int) -> str:
    """One text for many threads can be longer than all the room there is, and then nobody would hear of them. So it ends after the
    last line that fits, and says where the rest stands."""
    if len(text) < room or room < _ENOUGH:
        return text
    kept = text[: room - len(_REST) - 2]
    return f"{kept.rpartition(chr(10))[0] or kept}\n{_REST}"


def _grace(ask: Ask) -> float:
    return GRACE_S if ask.kind in KINDS else 0 if ask.kind in (WENT, RESTS) else STOOD_S


def came(thread: str, wanted: Mapping[str, float]) -> set[str]:
    """Which of these a message to this thread has named since it was said. Any other message says nothing about them. If T3
    can't say it, it is shown here, and at worst twice."""
    if not wanted:
        return set()
    begin = datetime.fromtimestamp(min(wanted.values()) - NEAR_S, UTC).isoformat()[:19]
    try:
        with _t3() as db:
            rows = db.execute(_CAME, (thread, begin)).fetchall()
    except HarnessError:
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


def _again(state: Path, found: World, lead: Address, asks: Collection[Ask], now: float) -> dict[str, str]:  # fmt: skip
    """What was read and is open all the same, once in an hour. A summary of the conversation may have left it out."""
    if not asks:
        return {}
    with migration_view.opened(store(state)) as db:
        ask = "SELECT max(at) FROM desk_told WHERE thread = ? AND what = 'open'"
        last = db.execute(ask, (lead[1],)).fetchone()[0] if db else None
    read = [found.mark(name).first for x in asks for name in (x.id, read_by(x, lead))]
    if now - max(last or 0, *read) < STILL_S:
        return {}
    return {x.id: f"Still open: {named(x, now)}: {threads.one_line(x.text, 100)}" for x in asks}  # fmt: skip


def _blind(state: Path, found: World, lead: Address, now: float, room: int, done: _Shown) -> list[str]:  # fmt: skip
    """What can't be seen or told right now. Whoever has a desk hears it once in a day."""
    out, _ = _fits([("", text) for text in found.blind], room)
    if not out:
        return []
    with migration_view.opened(store(state)) as db:
        ask = "SELECT at FROM desk_began WHERE thread = ?1 AND NOT EXISTS (SELECT 1 FROM desk_told WHERE thread = ?1 AND what = 'unseen' AND at > ?2)"
        if not db or not db.execute(ask, (lead[1], now - 86_400)).fetchone():
            return []
    done.tell(lead[1], ["unseen"])
    return out


def _for_lead(
    state: Path,
    found: World,
    lead: Address,
    now: float,
    begins: bool,
    room: int,
    done: _Shown,
) -> list[str]:
    """New questions at the next step. New lines at the beginning of a turn, and then every ten minutes at most. A turn begins with ten of
    them at most, the gravest first, and the number of the others. Of a hand-in that goes its way by itself only what differs from its order is
    said, once."""
    from harness_core import landing, who_hears

    if not who_hears.may_lead(found, lead):
        return []
    lines, asks = found.of(lead)
    was = {line.key: line for line in lines}
    moved = landing.later(state, found, lines)
    lines = [x for x in moved if x == was[x.key] or x.when <= now]
    own = {f"differs:{key(x.key, said)}": f"handed in · {x.unit}{said}" for x in moved if x not in lines and (said := differs(x)) and not found.read(was[x.key], lead)}  # fmt: skip
    own = {name: text for name, text in own.items() if not found.mark(name).seen}
    unread = [ask for ask in asks if not found.read(ask, lead)]
    fresh = [line for line in lines if not found.read(line, lead)]
    sent = {x.id: x.when for x in unread if x.kind in KINDS}
    named = came(lead[1], sent | {x.short: x.when for x in fresh})
    known = [ask for ask in unread if ask.id in named]
    told = [line for line in fresh if line.short in named]
    done.read(lead, told, known, now)
    late = gathered([ask for ask in unread if ask not in known], now, lambda ask: ask.when + _grace(ask))  # fmt: skip
    fresh = [line for line in fresh if line not in told]
    if fresh and not begins:
        with migration_view.opened(store(state)) as db:
            ask = "SELECT max(at) FROM desk_told WHERE thread = ? AND what = 'quiet'"
            last = db.execute(ask, (lead[1],)).fetchone()[0] if db else None
        if last and 0 <= now - last < QUIET_S:
            fresh = [line for line in fresh if line.ready]
    fresh.sort(key=lambda line: (not line.ready, -line.when))
    again = _again(state, found, lead, [x for x in asks if x not in unread and x.kind != RESTS], now) if begins else {}  # fmt: skip
    whose, all_ = dict[str, str](), together(found, late, now) | again
    for ask in asks:
        if ask.id in all_:
            whose.setdefault(all_[ask.id], ask.id)
    most = 2 * SHOWN if begins else SHOWN
    texts = [(id_, text) for text, id_ in whose.items()][:most]
    of = {id_: whose[text] for id_, text in all_.items()}
    some = fresh[: most - len(texts) if begins else most]
    notes = _notes(state, found, [was[x.key] for x in some], now)
    texts += [(x.key, brief(was[x.key], now, notes.get(x.key, ""))) for x in some]
    texts += [*own.items()][:most]
    space = room - len(HEAD) - 80
    out, names = _fits([(id_, _cut(text, space)) for id_, text in texts], space)
    if not out:
        return []
    first = [line for line in fresh if line.key in names]
    new = [ask for ask in asks if of.get(ask.id) in names]
    if more := len(fresh) - len(first) + len(asks) - len(new):
        out.append(f"And {more} more: `harness desk`.")
    done.read(lead, first, [ask for ask in new if ask.id not in again], now)
    done.rows += [(name, now, 0.0, "", now) for name in own if name in names]
    done.tell(
        lead[1],
        [*["quiet"] * bool(first), *["open"] * any(ask.id in again for ask in new)],
    )
    out += who_joins(state, found, lead, first, now, space - sum(len(t) + 1 for t in out))  # fmt: skip
    return [HEAD, *out, said_once.once(_ALL)]


def who_joins(state: Path, world: World, lead: Address, lines: Collection[Line], now: float, room: float = math.inf) -> list[str]:  # fmt: skip
    hint = "This project doesn't land by itself. Whoever leads it joins it after the checks on a clean export, and only the active lead pushes."
    repos = list[Collection[str]]()
    for x in lines:
        if x.ready and x.tip:
            if repo := repo_of(world, x):
                repos.append((repo,))
            else:
                who = threads.follow(world.moves, x.sender)
                known = world.repos.get(who) or world.origins.get(who, ("", ()))[1]
                repos.append(known or world.repos.get(world.now(x.lead), ()))
    if repos and room > len(hint):
        from harness_core import live, older

        with suppress(*neighbours.broken(), LookupError):
            roots = older.repositories(state)
            manual = set[str]()
            for r in set(chain.from_iterable(repos)) & roots.keys():
                with suppress(*neighbours.broken()):
                    if (roots[r] / ".git").exists() and not live.plan(roots[r]).line:
                        manual.add(r)
            if any(group and manual.issuperset(group) for group in repos):
                with writing(state, HOOK_S) as db:
                    ask = "INSERT OR IGNORE INTO desk_told(thread, what, at) VALUES(?, 'who joins', ?)"
                    return [hint] if db.execute(ask, (lead[1], now)).rowcount else []
    return []


def tell(state: Path, thread: str, what: Collection[str], now: float, over: str = "") -> None:  # fmt: skip
    """Note that a thread has been told this, and that `over` no longer holds."""
    with writing(state) as db:
        told(db, thread, what, now, over)


def told(db: sqlite3.Connection, thread: str, what: Collection[str], now: float, over: str, marks: Collection[str] = ()) -> None:  # fmt: skip
    """As `tell`, in the same transaction as the claim and any marks for the other machines."""
    db.execute("DELETE FROM desk_told WHERE thread = ? AND what = ?", (thread, over))
    _tell(db, [(thread, one) for one in what], now)
    if marks:
        _put(db, [(name, now, 0.0, "", now) for name in marks])


def _tell(db: sqlite3.Connection, told: Collection[tuple[str, str]], now: float) -> None:  # fmt: skip
    db.execute(
        "INSERT OR REPLACE INTO desk_told(thread, what, at) SELECT value ->> 0, value ->> 1, ? FROM json_each(?)",
        (now, json.dumps(list(told))),
    )
    db.execute("DELETE FROM desk_told WHERE at < ?", (now - PAST_S - KEPT_S,))


def _for_sender(
    state: Path, world_: World, mine: Address, room: int, done: _Shown
) -> list[str]:
    """What became of my questions. The lead's own machine takes care of unread hand-ins."""
    _, asks = world_.said_by(mine)
    if not asks:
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
        elif wrote and world_.open(one):
            said = f'Your lead has written to you since you said "{one.text}". If that settles it: `harness desk close {one.id}`.'
            texts.append((f"wrote:{one.id}", said))
    out, names = _fits([one for one in texts if one[0] not in told], room)
    done.tell(mine[1], names)
    return out


def brings(
    unit: str, ready: bool, text: str, short: str, details: Collection[str] = ()
) -> str:
    """The message that says the same as a line."""
    head = f"For your desk: {unit}, {'ready' if ready else 'report'}. {text} (harness desk, {short})"
    return "\n".join([head, *details])


GONE: Final = {
    "settled": "is settled",
    "cancelled": "was stopped by hand",
    "done": "has done its task",
    "failed": "stopped with an error",
    "held": "gets nothing, because T3 holds back what comes for it",
}


def why_not(passed: Collection[tuple[Address, str]]) -> str:
    """Why those who led first don't hear of it."""
    said = [GONE[why] for _, why in passed if why in GONE]
    return f"Your lead {said[0]}" if said else "You lead in the place of your own lead"


def last_lead(state: Path, thread: str) -> Address | None:
    """The most recent report of a local writer. A question or a warning names no lead."""
    with migration_view.opened(store(state)) as db:
        ask = "SELECT lead FROM desk_past WHERE thread = ? AND kind IN ('ready', 'report') AND at > ? ORDER BY at DESC LIMIT 1"
        row = (
            db.execute(ask, (thread, time.time() - 3 * KEPT_S)).fetchone()
            if db
            else None
        )
    return neighbours.address(row[0]) if row else None


def took_over(state: Path, since: Mapping[str, float]) -> set[str]:
    """Which of these threads of this machine have taken over somebody's desk since then. If nobody can say it now, none has."""
    here = threads.machine()
    with (
        suppress(sqlite3.Error, HarnessError),
        migration_view.opened(store(state), 0.1) as db,
    ):
        rows = db.execute("SELECT new, MAX(at) FROM desk_heirs WHERE at >= ? GROUP BY new", (min(since.values(), default=0),)) if db else ()  # fmt: skip
        last: dict[str, float] = {}
        for new, at in rows:
            name = "\t".join(str(new).removeprefix(LED).split("\t", 2)[:2])
            last[name] = max(last.get(name, 0), at)
        return {
            one for one, then in since.items() if last.get(f"{here}\t{one}", -1) >= then
        }
    return set()


def heir_of(mine: Address, heir: Address) -> str:
    other = f" --at {heir[0]}" if heir[0] != mine[0] else ""
    return f"Thread {heir[1]} leads in your place now. To lead again yourself: `harness desk take-over {heir[1]}{other}`."


def _led(state: Path, mine: Address, heir: Address, room: int, done: _Shown) -> str:
    """Whoever has led until now hears it once. It may have been a mistake."""
    said, name = heir_of(mine, heir), f"heir:{heir[1]}"
    with migration_view.opened(store(state)) as db:
        ask = "SELECT 1 FROM desk_told WHERE thread = ? AND what = ?"
        if len(said) >= room or (db and db.execute(ask, (mine[1], name)).fetchone()):
            return ""
    done.tell(mine[1], [name])
    return said


def between(state: Path, thread: str, now: float, begins: bool, room: int) -> str:
    """What a thread reads between two steps, as a lead and as somebody who has one. If somebody else is just writing, it is
    said at the next step."""
    if not (here := threads.machine()):
        return ""
    found, mine, done = glimpse(state, here), (here, thread), _Shown()
    if (heir := found.now(mine)) != mine:
        out = [_led(state, mine, heir, room, done)]
    else:
        out = _for_lead(state, found, mine, now, begins, room, done)
        left = room - sum(len(text) + 1 for text in out)
        out += _for_sender(state, found, mine, left, done)
        if begins:
            left = room - sum(len(text) + 1 for text in out)
            out += _blind(state, found, mine, now, left, done)
    done.write(state, now, HOOK_S)
    return "\n".join(out)


def builds_on(state: Path, thread: str, now: float, begins: bool, room: int) -> str:
    """A "don't" about a piece, once for each thread whose branch has commits that the open thread of this piece made first. Whoever speaks
    of a piece that nobody is called after has said it to their lead. What can't be noted is said all the same, rather twice than never,
    and as long as a repository can't be read, nobody has looked."""
    found, has, done = glimpse(state, threads.machine()), set[str](), _Shown()
    with migration_view.opened(store(state), HOOK_S) as db:
        told = {row[0] for row in db.execute("SELECT what FROM desk_told WHERE thread = ?", (thread,))} if db else set[str]()  # fmt: skip
    asks = [x for x in found.asks if x.kind == DONT and found.open(x) and f"dont:{x.id}" not in told and (begins or f"looked:{x.id}" not in told) and (found.here, thread) not in (x.sender, found.now(x.lead))]  # fmt: skip
    if not asks:
        return ""
    known = {who: unit_of(title) for who, (title, _) in found.titles.items()}
    whose = dict[str, set[Address]]()
    for x in asks:
        near = {*found.repos.get(found.now(x.sender), ()), *found.repos.get(found.now(x.lead), ())}  # fmt: skip
        whose[x.id] = {who for who, unit in known.items() if unit == x.unit and near & {*found.repos.get(who, ())}}  # fmt: skip
        if not whose[x.id] and known.get(found.now(x.sender), x.unit) != x.unit:
            whose[x.id] = {found.now(x.lead)}
    if not (asks := [x for x in asks if whose[x.id]]):
        return ""
    from harness_core import neighbours_list, own_changes, parity

    first = dict[str, tuple[float, Address]]()
    with neighbours.opened(state, HOOK_S) as db:
        parts = neighbours_list.parts(db) if db else []
    folders = {part.said["threads"][thread]["folder"] for part in parts if part.machine == found.here and thread in part.said.get("threads", {})} - {""}  # fmt: skip

    def new(repo: Path) -> set[str]:
        told = own_changes.published(repo, own_changes.lines_of(repo), ())[0]
        return {one.key for one in own_changes.commits(repo, ["HEAD"], told).values()}

    inside, closed = parity.apart(map(Path, folders), own_changes.around)
    read, unread = parity.apart([repo for all_ in inside.values() for repo, _ in all_], new)  # fmt: skip
    has.update(*read.values())
    for part, who, keys in ((part, who, row["keys"]) for part in parts for who, row in part.said.get("people", {}).items()):  # fmt: skip
        for key in has & keys.keys():
            one = keys[key][0] + part.shift, threads.follow(found.moves, neighbours.address(who))  # fmt: skip
            first[key] = min(first.get(key, one), one)
    made = {who for _, who in first.values()}
    said, names = _fits([(f"dont:{x.id}", f"Your branch has commits of {x.unit}, and since {since(now - x.when)} somebody says: \"{x.text}\" Ask your lead how to go on (`harness desk`, {x.id}).") for x in asks if made & whose[x.id]], room)  # fmt: skip
    looked = {
        f"looked:{x.id}"
        for x in asks
        if not (closed or unread) and not made & whose[x.id]
    } - told
    done.tell(thread, [*names, *looked])
    with suppress(sqlite3.Error, OSError, HarnessError):
        done.write(state, now, HOOK_S)
    return "\n".join(said)
