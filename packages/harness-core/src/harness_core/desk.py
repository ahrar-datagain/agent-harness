from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
import time
import zlib
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Generator, Mapping, Sequence
from contextlib import ExitStack, contextmanager, suppress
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
    from harness_core import live, older_git, running
    from harness_core.who_hears import Hears

WORD: Final = "word"
STUCK: Final = "stuck"
NO_READER: Final = "No reader has begun for an hour."
DONT: Final = "dont"
PART: Final = "part"
PARTS: Final = {"machines": "machines, room, disks, commits, notes, hooks and the settings of T3"}
ONCE: Final = "once"
NOTE: Final = " (note)"
FOLLOW: Final = "follow"
HANDOVER: Final = "handover:"
RETURNED: Final = HANDOVER + "returned:"
LED: Final = "led:"
HARNESS: Final[Address] = (PART, "b5d46474bfecf005c02371c2482df0486f8a4d52")
LEADS: Final = "harness desk take-over project"
_THREAD: Final = re.compile(r"(?:mcp|thread|node|import):|[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$")
OF_TICKETS: Final = ("ticket:", "start:")
LANDS: Final = "landing:"
PAIRED: Final = "live.pair."
NOTICED: Final = "harness:noticed:"
KINDS: Final = {
    WORD: "NEEDS YOUR WORD",
    STUCK: "IS STUCK",
    DONT: "SAYS DON'T",
}
STOPPED: Final = "stopped"
LIMIT: Final = "limit"
RESTS: Final = "rests"
WENT: Final = "went"
RESULT: Final = "launch result"
OUTSIDE: Final = {
    **{STOPPED: "IS STUCK", LIMIT: "IS STUCK", RESTS: "RESTS"},
    WENT: "HAS GONE ON",
}
NOBODY: Final[Address] = ("", "")
QUIET_S: Final = 600
STILL_S: Final = 3600
UNREAD_S: Final = 600
KEPT_S: Final = 14 * 86_400
LIVE: Final = "went live by itself"
LANDED: Final = "is on the main line"
BACK: Final = "was taken back"
RUNS: Final = (LIVE, LANDED, BACK)
OVER_S: Final = KEPT_S
PAST_S: Final = 90 * 86_400
_EACH_S: Final = 2 * 86_400
_ASKED_S: Final = 86_400
MOST: Final = 500
SENT: Final = 5000
LETTERS: Final = 300
SHORT: Final = 8
_KEY_SIZE: Final = 16
SHOWN: Final = 5
NEAR_S: Final = 10
HOOK_S: Final = 0.1
GRACE_S: Final = 60
STOOD_S: Final = 300
REST_S: Final = 600
_ID: Final = re.compile(r"[\w.:%@=+/-]{1,300}", re.ASCII)
_GRAVEST: Final = (DONT, WORD, STUCK, STOPPED, LIMIT, RESTS, WENT)
WORKS: Final = frozenset(("preparing", "starting", "running", "waiting"))
ENDED: Final = frozenset(("completed",))
_STILL: Final = {STOPPED: ("failed",), LIMIT: ("failed", "starting")}
NO_STOPS: Final = "could not read which threads have stopped"
NO_QUEUE: Final = "could not read which messages wait in T3's queue"
NO_DESK: Final = "could not read what lies on the desks of the leads"
NO_READINGS: Final = "could not read which commits readers have"

_DDL: Final = """
CREATE TABLE IF NOT EXISTS desk_lines(
  thread TEXT NOT NULL, unit TEXT NOT NULL, lead TEXT NOT NULL, ready INTEGER NOT NULL,
  text TEXT NOT NULL, unchecked TEXT NOT NULL, branch TEXT NOT NULL, tip TEXT NOT NULL, file TEXT NOT NULL,
  at REAL NOT NULL, asked TEXT NOT NULL DEFAULT '', seen TEXT NOT NULL DEFAULT '', different TEXT NOT NULL DEFAULT '',
  route TEXT NOT NULL DEFAULT '', said REAL NOT NULL DEFAULT 0, ticket TEXT NOT NULL DEFAULT '',
  progress TEXT NOT NULL DEFAULT '', progress_file TEXT NOT NULL DEFAULT '', reported REAL NOT NULL DEFAULT 0, PRIMARY KEY(thread, unit)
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
CREATE INDEX IF NOT EXISTS desk_reports ON desk_past(thread, lead, at) WHERE kind IN ('ready', 'report');
CREATE INDEX IF NOT EXISTS desk_questions ON desk_past(at, kind) WHERE kind GLOB 'once:*' OR kind GLOB 'follow:*';
"""

_THREADS: Final = "orchestration_v2_projection_threads"
_MESSAGES: Final = "orchestration_v2_projection_messages"
_RUNS: Final = "orchestration_v2_projection_runs"
_COLUMNS: Final[dict[str, Mapping[str, str]]] = {
    _THREADS: dict.fromkeys(("thread_id", "title", "payload_json"), "TEXT"),
    _MESSAGES: dict.fromkeys(("thread_id", "role", "updated_at", "payload_json"), "TEXT"),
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
_ASKED: Final = f"""
    SELECT DISTINCT {_json("m", "text", "linkedSender.environmentId", "linkedSender.threadId", "senderThreadId", "linkedSender.title")}
      FROM {_MESSAGES} m INDEXED BY {_MESSAGES}_latest_user_idx
     WHERE m.thread_id = ?1 AND m.role = 'user' AND m.updated_at >= ?2 AND {_json("m", "createdBy")} = 'agent'
       AND instr({_json("m", "text")}, ?3) > 0
     LIMIT 2
"""


class Line(NamedTuple):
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
    progress: str = ""
    progress_file: str = ""
    reported: float = 0.0

    @property
    def updated(self) -> float:
        return self.reported + (self.when - self.at) if self.reported else self.said

    @property
    def notice(self) -> Line:
        if self.reported <= self.at:
            return self
        return self._replace(at=self.reported, when=self.updated)

    @property
    def note(self) -> bool:
        return self.route == ONCE and not self.ready

    @property
    def key(self) -> str:
        return key(self.sender[1], self.unit)

    @property
    def short(self) -> str:
        return short(*self.sender, self.unit, self.at)


class Ask(NamedTuple):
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
    word: bool | None = None
    route: str = ""
    original: Address | None = None
    called: str = ""


class Mark(NamedTuple):
    seen: float
    over: float
    said: str
    first: float


_NONE: Final = Mark(0, 0, "", 0)


class Assignment(NamedTuple):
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
    here: str
    at: float = 0
    lines: list[Line] = field(default_factory=list[Line])
    asks: list[Ask] = field(default_factory=list[Ask])
    marks: dict[str, Mark] = field(default_factory=dict[str, Mark])
    moved: dict[Address, Address] = field(default_factory=dict[Address, Address])
    states: dict[Address, str] = field(default_factory=dict[Address, str])
    machines: dict[str, str] = field(default_factory=dict[str, str])
    unread: set[str] = field(default_factory=set[str])
    listed: dict[str, float] = field(default_factory=dict[str, float])
    left: dict[Address, float] = field(default_factory=dict[Address, float])
    done: set[Address] = field(default_factory=set[Address])
    rested: dict[Address, str] = field(default_factory=dict[Address, str])
    alive: dict[Address, float] = field(default_factory=dict[Address, float])
    led: dict[Address, Address] = field(default_factory=dict[Address, Address])
    noted: dict[Address, float] = field(default_factory=dict[Address, float])
    moves: dict[Address, Address] = field(default_factory=dict[Address, Address])
    unseen: set[str] = field(default_factory=set[str])
    lost: dict[str, str] = field(default_factory=dict[str, str])
    blind: list[str] = field(default_factory=list[str])
    last: dict[Address, float] = field(default_factory=dict[Address, float])
    trouble: str = ""
    repos: dict[Address, Collection[str]] = field(default_factory=dict[Address, Collection[str]])
    projects: dict[Address, str] = field(default_factory=dict[Address, str])
    heirs: list[tuple[float, Address, Address]] = field(default_factory=list[tuple[float, Address, Address]])
    heard: dict[tuple[str, Address], float] = field(default_factory=dict[tuple[str, Address], float])
    readings: dict[str, tuple[float, Row]] = field(default_factory=dict[str, tuple[float, Row]])
    older: dict[str, Row] = field(default_factory=dict[str, Row])
    boards: dict[str, tuple[float, Row]] = field(default_factory=dict[str, tuple[float, Row]])
    tickets: dict[str, tuple[float, Row]] = field(default_factory=dict[str, tuple[float, Row]])
    titles: dict[Address, tuple[str, float]] = field(default_factory=dict[Address, tuple[str, float]])
    began: dict[Address, float] = field(default_factory=dict[Address, float])
    asked: dict[Address, float] = field(default_factory=dict[Address, float])
    queue_held: set[Address] = field(default_factory=set[Address])
    moving: set[Address] = field(default_factory=set[Address])
    words: list[Assignment] = field(default_factory=list[Assignment])
    local_words: dict[Assignment, str] = field(default_factory=dict[Assignment, str])
    old_notices: bool = False
    past: list[tuple[float, Address, Address]] = field(default_factory=list[tuple[float, Address, Address]])
    spoke: list[tuple[float, Address, Address, float]] = field(default_factory=list[tuple[float, Address, Address, float]])
    launches: dict[Address, tuple[Address, float]] = field(default_factory=dict[Address, tuple[Address, float]])
    continued: dict[Address, tuple[Address, float]] = field(default_factory=dict[Address, tuple[Address, float]])
    reported: list[tuple[float, Address, Address, float]] = field(default_factory=list[tuple[float, Address, Address, float]])
    still: dict[Address, tuple[bool, str]] = field(default_factory=dict[Address, tuple[bool, str]])
    stop_replies: dict[Address, tuple[Address, float]] = field(default_factory=dict[Address, tuple[Address, float]])
    origins: dict[Address, tuple[str, Collection[str]]] = field(default_factory=dict[Address, tuple[str, Collection[str]]])
    handed_in: dict[Address, set[str]] = field(default_factory=dict[Address, set[str]])
    roots: dict[str, Collection[str]] = field(default_factory=dict[str, Collection[str]])
    children: set[Address] = field(default_factory=set[Address])
    fresh: bool = False
    known: Any = field(default=None, repr=False, compare=False)
    newest: dict[tuple[Address, str], Line] = field(default_factory=dict[tuple[Address, str], Line])
    last_line: dict[Address, Line] = field(default_factory=dict[Address, Line])
    halted: dict[tuple[Address, str], float] = field(default_factory=dict[tuple[Address, str], float])
    verdicts: dict[str, str] = field(default_factory=dict[str, str])
    told: dict[str, tuple[str, float]] = field(default_factory=dict[str, tuple[str, float]])
    listed_before_silence: dict[str, float] = field(default_factory=dict[str, float])
    thread_versions: set[tuple[str, int, float]] = field(default_factory=set[tuple[str, int, float]])
    claimed_at: dict[tuple[Address, Address], float] = field(default_factory=dict[tuple[Address, Address], float])
    decisions: dict[str, set[tuple[Address, str]]] = field(default_factory=dict[str, set[tuple[Address, str]]])
    returned: dict[str, tuple[Address, str]] = field(default_factory=dict[str, tuple[Address, str]])

    comparison_state: Path | None = None

    def now(self, address: Address) -> Address:
        from harness_core import who_hears

        return who_hears.whose(self, address)

    @property
    def keys(self) -> set[str]:
        return {key for _, said in self.tickets.values() for key in said.get("keys", ())}

    def typed(self, address: Address) -> Address:
        ids = {name: id_ for id_, (name, _) in self.told.items()}
        return ids.get(address[0], address[0]), address[1]

    def hears(self, one: Line | Ask) -> Hears:
        from harness_core import who_hears

        return who_hears.news(self, one)

    def mark(self, what: str) -> Mark:
        return self.marks.get(what, _NONE)

    def read(self, one: Line | Ask, whom: Address | None = None) -> bool:
        from harness_core import who_hears

        whom = whom or self.hears(one).whom or one.lead
        return who_hears.has_read(self, one, whom)

    def dealt(self, line: Line) -> float:
        mark = self.mark(line.key)
        return mark.first or mark.over if mark.over >= line.at else self.dropped(line)

    def unfinished(self) -> dict[Address, Line | Ask]:
        asks = [(ask.when, ask) for ask in self.asks if ask.kind in KINDS and ask.route != ONCE and self.open(ask)]
        lines = [(line.said, line) for line in self.latest() if line.ready and line.route != ONCE and not self.dealt(line)]
        both = sorted((*asks, *lines), key=lambda one: one[0])
        return {self.now(one.sender): one for _, one in both if is_thread(one.sender)}

    def dropped(self, one: Line | Ask) -> float:
        when = self.halted.get((self.now(one.sender), one.unit), 0)
        return when if when >= (one.said if isinstance(one, Line) else one.when) else 0

    def became(self, line: Line) -> str:
        mark = self.mark(line.key)
        if mark.over >= line.at:
            return mark.said or "dealt with"
        if self.dealt(line):
            return "stopped"
        who = self.now(line.sender)
        there = who in self.states and who not in self.done and self.last_line.get(who, line) == line
        return "" if line.ready or there or not self.read(line) else "read"

    def open(self, ask: Ask) -> bool:

        if ask.kind == STUCK and ask.text.startswith(
            (
                "No reader has begun for an hour:",
                "2 readers one after the other ended without a verdict",
            )
        ):
            return False
        if ask.over or self.dropped(ask):
            return False
        if ask.kind == DONT:
            if _resolved(self, ask):
                return False
        elif self.mark(ask.id).over >= ask.at:
            return False
        if ask.kind == RESTS:
            return self.rests(ask.sender)
        if ask.kind in _STILL:
            return self._wanted(ask)
        line = self.newest.get((self.now(ask.sender), ask.unit))
        if ask.kind == STUCK and ask.text == NO_READER and line:
            return line.ready and ask.at >= line.at and not self.dealt(line) and line.tip not in self.verdicts
        if not line or not line.ready or not (end := self.dealt(line)):
            return True
        if self.mark(line.key).said not in (LIVE, LANDED):
            return True
        return ask.at > line.at and (ask.kind == DONT or ask.when > end)

    def rests(self, who: Address) -> bool:
        return self.states.get(who) in ENDED and who not in self.moving

    def _wanted(self, ask: Ask) -> bool:
        if ask.sender[0] == self.here and self.states.get(ask.sender) not in _STILL[ask.kind]:
            return False
        who = self.now(ask.sender)
        lines = [line for (one, _), line in self.newest.items() if one == who and not line.note]
        last = max(lines, key=lambda line: line.said, default=None)
        if not last or not last.ready:
            return True
        begun = self.began.get(who, 0) > last.said
        return begun or any(self.verdicts.get(x.tip) == "fix" and x.ready and not self.dealt(x) for x in lines)

    def latest(self, lead: Address | None = None) -> list[Line]:
        newest: dict[tuple[Address, str], Line] = {}
        for line in self.lines:
            if lead is not None and not self.on(line, lead):
                continue
            name = self.now(line.sender), line.unit
            if name not in newest or newest[name].said < line.said:
                newest[name] = line
        return list(newest.values())

    def _after_landing(self, line: Line) -> Line:
        if not line.progress:
            return line
        mark = self.mark(line.key)
        if mark.said not in (LANDED, LIVE) or not line.at <= mark.over < line.reported or line.updated <= mark.first or self.dropped(line):
            return line
        return Line(
            *(line.sender, line.unit, line.lead, False, line.progress, "", line.branch, line.tip, line.progress_file),
            line.reported,
            line.updated,
            route=line.route,
            original=line.original,
            said=line.updated,
            reported=line.reported,
        )

    def units(self, project: str, mine: Address | None = None) -> list[Line]:
        if mine is None:
            repos = {repo for who, title in self.projects.items() if title == project for repo in self.repos.get(who, ())}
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
        hands: dict[str, Line] = {}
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
            if line.ready and line.tip and (line.unit not in hands or hands[line.unit].said < line.said):
                hands[line.unit] = line
            if line.unit not in newest or newest[line.unit].updated < line.updated:
                newest[line.unit] = line
        for unit, line in newest.items():
            if line.progress:
                shown = self._after_landing(line)
                newest[unit] = shown._replace(text=line.progress, when=line.updated)
            elif not line.ready and (hand := hands.get(unit)) and hand.tip == line.tip:
                if self.now(hand.lead) == self.now(line.sender) and not self.dealt(hand):
                    newest[unit] = hand._replace(text=line.text, when=line.when)
        return sorted(newest.values(), key=lambda x: (-x.when, x.unit))

    def said_by(self, mine: Address) -> tuple[list[Line], list[Ask]]:
        lines = [line for line in self.lines if self.now(line.sender) == mine]
        newest = {line.unit: line for line in sorted(lines, key=lambda x: x.said)}
        asks = [ask for ask in self.asks if self.now(ask.sender) == mine]
        return [*newest.values()], [ask for ask in asks if not ask.over and ask.kind in KINDS]

    def on(self, one: Line | Ask, lead: Address) -> bool:
        from harness_core import who_hears

        if not lead[1]:
            return who_hears.nobody_yet(self, one)
        if self.now(one.sender) == lead:
            return False
        return self.now(who_hears.recipient(self, one)) == lead or self.hears(one).whom == lead

    def of(self, lead: Address) -> tuple[list[Line], list[Ask]]:
        reports = map(self._after_landing, self.latest(lead))
        lines = [x for x in reports if not self.dealt(x) and (x.ready or not lead[1] or not self.read(x, lead))]
        if self.comparison_state and lead[0] == self.here:
            from harness_core import desk_return

            known = {line.key for line in lines}
            lines.extend(x for x in desk_return.visible(self.comparison_state, self, lead) if not self.dealt(x) and x.key not in known)
        asks = [ask for ask in self.asks if self.open(ask) and self.on(ask, lead)]
        asks = [ask for ask in asks if ask.kind != WENT or lead[1] and not self.read(ask, lead)]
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
    name = one.key if isinstance(one, Line) else one.id
    return f"{name}.{key(*whom)[:SHORT]}"


def short(machine: str, thread: str, unit: str, at: float) -> str:
    return key(f"{machine}\n{thread}\n{unit}", str(float(at)))[:SHORT]


class No(HarnessError):
    def __init__(self, code: str, said: str) -> None:
        super().__init__(code)
        self.said = said


def store(state: Path) -> Path:
    return state / "desk" / "desk.sqlite3"


@contextmanager
def writing(state: Path, wait: float = 5, also: str = "", reads: bool = False) -> Generator[sqlite3.Connection]:
    with migration_view.writing(state, store(state), wait, _DDL + also, reads) as db:
        yield db


_LED: Final = "SELECT 1 FROM sqlite_master WHERE name = 'desk_led'"


def objection(sender: Address, id_: str, at: float) -> str:
    return f"dont:{id_}:{float(at).hex()}:{key(*sender)}"


def receipt_for(name: str, seen: float, over: float) -> bool:
    return name.startswith("dont:") and seen == over > 0 and name.split(":")[2:3] == [float(over).hex()]


def _receipt(ask: Ask, now: float) -> _Row:
    return objection(ask.sender, ask.id, ask.at), ask.at, ask.at, "", now


def stage_answers(db: sqlite3.Connection, source: str, answers: Mapping[str, float]) -> None:
    if answers:
        db.execute(
            """INSERT INTO kept(name, at, said) SELECT ? || key, value, ? FROM json_each(?) WHERE true
               ON CONFLICT(name) DO UPDATE SET said = excluded.said""",
            (source, json.dumps(token_hex(8)), json.dumps(answers)),
        )


def _staged(db: sqlite3.Connection) -> dict[str, Mark]:
    return {name: Mark(at, 0, version, 0) for name, at, version in db.execute("SELECT name, at, said FROM kept WHERE name GLOB '!*:dont:*'")}


def _retire(db: sqlite3.Connection, versions: Mapping[str, str]) -> None:
    db.execute("DELETE FROM kept WHERE (name, said) IN (SELECT key, value FROM json_each(?))", (json.dumps(versions),))


def _resolved(found: World, ask: Ask) -> bool:
    receipt = objection(ask.sender, ask.id, ask.at)
    proof = found.mark(receipt)
    if proof.seen == proof.over == ask.at:
        return True
    question = receipt.rpartition(":")[0]
    return question not in found.marks and (
        found.mark(ask.id).over == ask.at or found.mark("!local:" + question).seen == ask.at or found.mark("!peer:" + question).seen == ask.at
    )


def _proofs(db: sqlite3.Connection, wanted: Collection[str]) -> Row:
    query = "SELECT name, at FROM kept WHERE name IN (SELECT value FROM json_each(?)) AND said = '1'"
    return {name: [at, at, "", at] for name, at in db.execute(query, (json.dumps(list(wanted)),))}


def _own(state: Path, now: float, wait: float = 1, *, history: bool = False, wanted: Collection[str] = (), here: str = "") -> Row:
    found: Row = {"lines": [], "asks": [], "marks": {}, "heirs": [], "blind": [], "led": {}}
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
        ask = "SELECT * FROM desk_asks WHERE at > ? OR (kind = ? AND over = 0)"
        found["asks"] = [dict(row) for row in db.execute(ask, (now - PAST_S, DONT))]
        if found["asks"]:
            routes = {
                (kind.partition(":")[2], at): kind.partition(":")[0]
                for kind, at in db.execute("SELECT kind, at FROM desk_past WHERE kind GLOB 'once:*' OR kind GLOB 'follow:*'")
            }
            for ask_ in found["asks"]:
                if route := routes.get((ask_["id"], ask_["at"])):
                    ask_["route"] = route
        local = [one for one in found["asks"] if one["kind"] == DONT and not one["over"]]
        if local or wanted:
            here = here or threads.machine()
            keys = {objection((here, one["thread"]), one["id"], one["at"]) for one in local}
            found["marks"].update(_proofs(db, keys.union(wanted)))
            if keys:
                with neighbours.opened(state, wait) as peers:
                    if peers:
                        found["marks"].update(_proofs(peers, keys - found["marks"].keys()))
        found["marks"].update(_staged(db))
        for row in db.execute("SELECT * FROM desk_marks"):
            what, seen, over = row["what"], row["seen"], row["over"]
            taken = over and (over == seen or row["said"] in RUNS) and (len(what) == _KEY_SIZE or row["said"])
            found["marks"][what] = [
                seen,
                over,
                row["said"],
                row["at"] if taken else row["first"],
            ]
        if db.execute("SELECT 1 FROM sqlite_master WHERE name = 'desk_heirs'").fetchone():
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
        blind = db.execute("SELECT what FROM desk_told WHERE thread = '' AND what LIKE 'blind:%'")
        found["blind"] = [row[0].split(":", 2)[-1] for row in blind]
    return found


_SUBJECT: Final = re.compile(rf"(?:own:|taken:)?([0-9a-f]{{{_KEY_SIZE}}}|[0-9a-f]{{6}})(?=\.|$)")


def _needed(marks: Mapping[str, Sequence[Any]], named: Collection[str], now: float, lines: Sequence[Row] = (), turn: int = 0) -> Row:

    def batch(keys: set[str], limit: int = SENT) -> set[str]:
        if len(keys) <= limit:
            return keys
        start = turn * limit % len(keys)
        ordered = sorted(keys)
        return set((ordered[start:] + ordered[:start])[:limit])

    requests = {name for name in named if name.startswith("need:dont:")}
    receipts = {name for name in marks if name.startswith("dont:")}
    needed = receipts.intersection(named)
    named = {name for name in named if not name.startswith(("need:dont:", "dont:"))}

    def gone(name: str) -> bool:
        its = _SUBJECT.match(name)
        return bool(len(named) > int("low." in named) and its and its[1] not in named and not (name in named and _REFERENCE.fullmatch(name)))

    pairs = {name for name in marks if name.startswith(PAIRED)}
    held = {name for name, mark in marks.items() if mark[1] or name.startswith(_OWN)} - pairs
    answered = {one for name in receipts if (one := name.split(":")[1]) in marks and marks[one][1] == marks[name][1]}
    whole = {name: marks[name] for name in held - receipts - answered if marks[name][3] > now - 86_400 or not gone(name)}
    current = {name for name in receipts if marks[name][3] > now - PAST_S - OVER_S}
    wanted = batch(needed, SENT // 2)
    for name in wanted | batch((current | needed) - wanted, SENT - len(wanted)):
        if not marks[name][0]:
            continue
        whole[name] = marks[name]
        id_ = name.split(":")[1]
        if id_ in marks and marks[id_][1] == marks[name][1]:
            whole[id_] = marks[id_]
    whole.update(dict.fromkeys(batch(requests), [1, 0, "", 1]))
    if "low." in named:
        whole = {name: mark for name, mark in whole.items() if not name.startswith("low.") or name in named}
    if pairs:
        by_tip = {(name.rpartition(".")[2], marks[name][0]): name for name in pairs}
        for line in lines:
            if not line["ready"] or not line["tip"]:
                continue
            at = line.get("said") or line["at"]
            sqlite_times = (at, math.nextafter(at, -math.inf), math.nextafter(at, math.inf))
            for seen in sqlite_times:
                if name := by_tip.get((line["tip"], seen)):
                    whole[name] = marks[name]
                    break
    read = sorted((name for name in marks.keys() - held - pairs if not name.startswith("!")), key=lambda name: -marks[name][3])
    return whole | {name: marks[name] for name in read[: max(2 * MOST, 4 * MOST - len(whole))]}


_SCOPED_REPLIES: Final = "desk:scoped-replies:"


def everywhere(
    state: Path,
    now: float,
    names: Collection[str] = (),
    left: Mapping[str, float] = MappingProxyType({}),
    stops: Collection[Row] = (),
    named: Collection[str] = (),
) -> Row:
    from harness_core import neighbours_list

    here = threads.machine()
    wanted = {name for name in named if name.startswith("dont:")}
    said = _own(state, now, history=True, wanted=wanted, here=here)
    missing = {name for name in wanted if name in named and name not in said["marks"]}
    if missing:
        with neighbours.opened(state) as peers:
            if peers:
                said["marks"].update({name: mark for name, mark in _proofs(peers, missing).items() if mark[0]})
    active = set(names) | left.keys()
    lines = sorted(
        (row for row in said["lines"] if not row["thread"].startswith(NOTICED + LED)),
        key=lambda row: -row["at"],
    )[:SENT]
    lines.extend(row for row in said["lines"] if row["thread"].startswith(NOTICED + LED))
    current = {(line["thread"], line["lead"], line["at"]) for line in lines}
    turn = 0
    if sum(name.startswith("need:dont:") for name in named) > SENT or sum(name.startswith("dont:") for name in said["marks"]) > SENT:
        with writing(state) as db:
            turn = db.execute(
                """INSERT INTO kept(name, at, said) VALUES('desk:objections', 0, '1')
                   ON CONFLICT(name) DO UPDATE SET at = at + 1 RETURNING CAST(at AS INTEGER)"""
            ).fetchone()[0]
    marks = _needed(said["marks"], named, now, lines, turn)
    if here:
        marks[_SCOPED_REPLIES + here] = list(_NONE)
    holds: list[Row] = []
    other: list[Row] = []
    for row in said["asks"]:
        if row["kind"] == DONT and not row["over"]:
            proof = objection((here, row["thread"]), row["id"], row["at"])
            if not said["marks"].get(proof, _NONE)[0]:
                holds.append(row)
                continue
            if proof not in marks:
                continue
        if not row["over"] or row["over"] > now - OVER_S:
            other.append(row)
    budget = neighbours_list.LARGEST // 2
    smallest = len(neighbours_list.text(dict.fromkeys(("id", "thread", "lead", "kind", "text", "meanwhile", "unit", "at", "over"), "")))
    if len(holds) > budget // smallest or len(neighbours_list.text(holds)) > budget:
        raise No("desk_too_many_objections", "The open objections cannot all fit in one desk report.")
    asks = holds + sorted(other, key=lambda row: -row["at"])[: max(0, SENT - len(holds))]
    return {
        "lines": lines,
        "past": [[at, thread, lead] for at, thread, lead in said.get("past", ()) if thread in active and (thread, lead, at) not in current],
        "spoke": [[*row] for row in said.get("spoke", ()) if row[1] in active][: 4 * MOST],
        "asks": asks,
        "led": dict(
            sorted(
                ((id_, both) for id_, both in said["led"].items() if id_ in active),
                key=lambda one: -one[1][1],
            )[: 4 * MOST]
        ),
        "left": dict(sorted(left.items(), key=lambda one: -one[1])[: 4 * MOST]),
        "stops": [*stops][:MOST],
        "marks": marks,
        "heirs": said["heirs"],
    }


def _known(ask: Ask, kinds: Collection[str], usual: str) -> Ask:
    return ask if ask.kind in kinds else ask._replace(kind=usual, called=ask.kind)


def claim_id(source: Address, target: Address, at: float) -> str:
    return key("handover", json.dumps([source, target, at]))


def pending_handover(who: Address) -> bool:
    return not who[1] and who[0].startswith(HANDOVER)


def _add(world: World, machine: str, said: Row, shift: float) -> None:
    def address(joined: str) -> Address:
        return neighbours.address(joined)

    if "marks" in said and "asks" in said:
        capability = _SCOPED_REPLIES + machine
        world.marks.pop("!" + capability, None)
        if said["marks"].get(capability) == list(_NONE):
            world.marks["!" + capability] = _NONE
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
                "progress": "",
                "progress_file": "",
                "reported": 0.0,
            }
            | row
            | whose
            | {"said": (row.get("said") or row["at"]) + shift}
        )
        world.lines.append(Line(**{name: about[name] for name in Line._fields}))
    for row in said.get("asks", ()):
        whose = {"sender": (machine, row["thread"]), "when": row["at"] + shift}
        about = {"route": "", "original": None, "called": ""} | row | whose | {"lead": address(row["lead"]), "word": None}
        ask = Ask(**{name: about[name] for name in Ask._fields})
        if ask.kind == DONT:
            question, _, source = objection(ask.sender, ask.id, ask.at).rpartition(":")
            first = world.marks.setdefault("from:" + question, Mark(0, 0, source, 0))
            if first.said != source:
                world.marks[question] = _NONE
        world.asks.append(_known(ask, KINDS, WORD))
    for old, new, when in said.get("heirs", ()):
        if old.startswith(LED):
            if not new.startswith(LED) or old.count("\t") != 2 or new.count("\t") not in (1, 3):
                continue
            word = _assignment(old, new, when + shift)
            world.words.append(word)
            if machine == world.here:
                world.local_words[word] = old
        else:
            source, target = address(old), address(new)
            world.heirs.append((when + shift, source, target))
            if source[0] != PART and target[0] == machine:
                world.claimed_at[source, target] = when
    for when, thread, to in said.get("past", ()):
        world.past.append((when + shift, (machine, thread), address(to)))
    for when, thread, to in said.get("spoke", ()):
        world.reported.append((when + shift, (machine, thread), address(to), when))
    for what, (seen, over, text, first) in said.get("marks", {}).items():
        if what.startswith((_SCOPED_REPLIES, "!" + _SCOPED_REPLIES)):
            continue
        if receipt_for(what, seen, over):
            world.marks[what.rpartition(":")[0]] = Mark(seen, over, "", first + shift)
        if what.startswith(HANDOVER):
            by, _, answer = text.partition(" ")
            if what.startswith(RETURNED):
                if by and seen == over == first and over:
                    world.returned[what.removeprefix(RETURNED)] = (machine, by), answer
            else:
                world.decisions.setdefault(what, set()).add(((machine, by), answer if seen == over == first and over else ""))
            continue
        if what.startswith(GOES):
            seen, over = seen + shift, over + shift
        last = world.mark(what)
        if (over, seen) > (last.over, last.seen):
            world.marks[what] = Mark(seen, over, text, first + shift)


AGAIN: Final = "again"
ITSELF: Final = "itself"


def clock(at: float) -> str:
    return time.strftime("%H:%M %Z", time.localtime(at))


def _until(seconds: float) -> str:
    minutes, hours = math.ceil(seconds / 60), math.ceil(seconds / 3600)
    if minutes < 60:
        return f"{minutes} min"
    return f"{hours} h" if hours <= 48 else f"{math.ceil(seconds / 86_400)} days"


def _stops(world: World, machine: str, said: Row, shift: float) -> None:
    from harness_core import readings

    for row in said.get("stops", ()):
        if row["thread"].startswith(readings.OURS):
            continue
        resets, when = row["resets"] and row["resets"] + shift, row["at"] + shift
        left = resets - world.at if resets else 0
        said_, again = row["text"], AGAIN if left < 0 else ""
        if row["kind"] == WENT:
            said_, again = f"stopped at {clock(resets)}, its account was empty, and has gone on with {said_} since {clock(when)}", ""
            if row.get("goes") and row.get("to"):
                world.continued[machine, row["thread"]] = neighbours.address(row["to"]), resets
        elif left > 0 and row.get("goes"):
            said_, again = f"{said_}. It goes on by itself in {_until(left)} at the latest, at {clock(resets)}", ITSELF
        elif left > 0:
            said_ += f", room again in {_until(left)} at the latest"
        if row.get("until"):
            when = max(when, row["until"] + shift - STOOD_S)
        what = row["kind"], said_, again, row["at"], 0, when, row.get("word")
        for lead in (NOBODY, *([neighbours.address(row["to"])] if row.get("to") else ())):
            ask = Ask(row["id"], (machine, row["thread"]), row["unit"], lead, *what)
            world.asks.append(_known(ask, OUTSIDE, STOPPED))


def _pieces(state: Path, world: World, wait: float) -> None:
    from harness_core import readings, who_hears

    replies = {name: mark for name, mark in world.marks.items() if mark.over and _REFERENCE.fullmatch(name)}
    if replies:
        counts = Counter(ask.id for ask in world.asks if not ask.over)
        for index, ask in enumerate(world.asks):
            if ask.kind not in (WORD, STUCK) or ask.called or (ask.over and ours(ask)):
                continue
            name = answer_reference(ask)
            if not (reply := replies.get(name)) or reply.over != ask.at:
                continue
            if not ours(ask):
                world.asks[index] = ask._replace(id=name)
            elif counts[ask.id] == 1 and world.mark(ask.id).over < ask.at:
                world.marks[ask.id] = reply

    world.newest = {(world.now(line.sender), line.unit): line for line in world.latest()}
    world.last_line = {who: line for (who, _), line in sorted(world.newest.items(), key=lambda one: one[1].said) if not line.note}
    ready = [line for line in world.newest.values() if line.ready and line.tip]
    with suppress(*readings.broken()):
        its = readings.known(state, world, world.at, {line.tip for line in ready}, wait=wait)
        world.verdicts = {tip: one.state for (tip, whose), one in its.tips.items() if not whose and one.state != readings.VOID}
        named = {one.unit for one in its.stops if one.unit}
        for line in world.newest.values():
            if line.unit in named and (repo := world.mark(_itself(line)).said):
                for who in {world.now(line.sender), world.now(line.lead)} - {NOBODY}:
                    world.handed_in.setdefault(who, set()).add(repo)
        for one in (*world.newest.values(), *world.asks):
            if one.unit in named:
                lead = world.now(one.lead) if one.lead[1] else who_hears.leads(world, one.sender)
                if (stop := its.stopped(lead or world.now(one.sender), one.unit)) and stop.unit:
                    world.halted[world.now(one.sender), one.unit] = stop.when


def _rests(world: World) -> None:
    from harness_core import readings, who_hears

    states, now_ = {**world.rested, **world.states}, cache(world.now)
    orders: dict[tuple[Address, Address], tuple[float, float]] = defaultdict(lambda: (0, 0))
    said: dict[tuple[Address, Address], float] = defaultdict(float)
    for when, sender, to, at in world.spoke:
        if world.stop_replies.get(to) == (sender, at) and not world.machines.get(to[0]):
            continue
        both = now_(sender), now_(to)
        orders[both] = max(orders[both], (when, at))
    own = [(x.said, x.sender, x.lead) for x in world.lines]
    own += [(x.when, x.sender, x.lead) for x in world.asks if x.kind in KINDS]
    for when, sender, to in chain((x[:3] for x in (*world.spoke, *world.reported)), own):
        both = now_(sender), now_(to)
        said[both] = max(said[both], when)

    owes: dict[Address, Ask] = {}
    for who, (_, words) in world.still.items():
        lead = who_hears.leads(world, who)
        if not lead or not world.rests(who):
            continue
        wrote, at = orders[lead, who]
        if who_hears.subject_captain(world, who) and (starter := who_hears.started_by(world, who)):
            starter = now_(starter)
            request = orders[starter, who]
            if request[0] > said[who, starter]:
                wrote, at = max((wrote, at), request)
        if wrote > said[who, lead]:
            unit = unit_of(world.titles.get(who, (who[1], 0))[0])
            id_ = key(f"{who[1]}\n{RESTS}", str(at))[:6]
            owes[who] = Ask(id_, who, unit, lead, RESTS, words, "", at, 0, world.last.get(who, world.at))
    if not owes:
        return
    waits = {who for who, (wakes, _) in world.still.items() if wakes}
    for (who, _), x in world.newest.items():
        if x.ready and x.tip and not world.dealt(x) and world.at - x.said < who_hears.OLD_S and world.verdicts.get(x.tip, readings.OPEN) == readings.OPEN:
            waits.add(who)
    todo = [*waits, *(who for who, state in states.items() if state in WORKS or state == "queued")]
    todo += [who for who, ask in owes.items() if not world.read(ask, ask.lead)]
    while todo:
        if (lead := who_hears.leads(world, todo.pop())) and lead not in waits:
            waits.add(lead)
            todo.append(lead)
    world.asks += [ask for who, ask in owes.items() if world.at - ask.when >= REST_S and who not in waits]


def _part(found: World, machine: str, at: float, said: Row) -> None:
    for old, to in said["moved"].items():
        found.moved[machine, old] = neighbours.address(to)
    shift = at - said["made"]
    found.readings[machine] = shift, said.get("readings", {})
    if said.get("older"):
        found.older[machine] = said["older"]
    found.boards[machine] = shift, said.get("board", {})
    tickets: Row = said.get("tickets", {})
    if "could not read which tickets the threads work on" in said["unread"]:
        tickets = {**tickets, "unavailable": True}
        tickets.pop("threads", None)
        tickets.pop("history", None)
    found.tickets[machine] = shift, tickets
    for id_, row in said["threads"].items():
        found.states[machine, id_] = row["state"]
        if row.get("parent") or row.get("helper") or id_.startswith("thread:subagent:"):
            found.children.add((machine, id_))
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
    found.queue_held.update((machine, id_) for id_ in said.get("waits", {}).get("held", ()))
    found.machines[machine] = said["trouble"] or (NO_QUEUE if NO_QUEUE in said["unread"] else "")
    found.listed[machine] = at
    for old, (lead, when) in said.get("desk", {}).get("led", {}).items():
        found.led[machine, old] = neighbours.address(lead) if lead else NOBODY
        found.noted[machine, old] = when + shift
    for old, when in said.get("desk", {}).get("left", {}).items():
        found.left[machine, old] = when + shift if when > 0 else 0
    its = {"desk": NO_DESK, "readings": NO_READINGS}
    if lost := [part for part, why in its.items() if why in said["unread"]]:
        from harness_core.words import told_at

        began = min(said.get("since", {}).get(part, said["made"]) for part in lost)
        found.lost[machine] = f"it {' and '.join(its[part] for part in lost)} since {told_at(began + shift)}"
        if machine != found.here:
            name = found.told[machine][0] or "Another machine"
            found.blind.append(f"{name}: {found.lost[machine]}. What stands here of that may be old or incomplete.")
    if why := said["trouble"] or (NO_STOPS in said["unread"] and "it could not be read"):
        found.unseen.add(machine)
        where = "here" if machine == found.here else "on another machine"
        found.blind.append(f"It can't be seen {where} right now which threads have stopped: {why}.")
    _stops(found, machine, said.get("desk", {}), shift)
    fresh = "still" not in said.get("since", {}) and "could not read how threads rest" not in said["unread"]
    for id_, (wakes, last) in said.get("still", {}).items():
        found.still[machine, id_] = bool(wakes), last
        row = said["threads"].get(id_, {})
        if not fresh or wakes or row.get("state") != "completed" or not (reply := row.get("stop_reply")):
            continue
        (where, sender), order, ended = reply
        pair = "\t".join((id_, where, sender))
        if 0 < order < ended == row.get("ended") <= said["made"] and order == said["heard"].get(pair) and order != said.get("told", {}).get(pair):
            found.stop_replies[machine, id_] = (where, sender), order
    if machine == found.here:
        for pair, when in said.get("told", {}).items():
            parent, where, launched = pair.split("\t", 2)
            if launched.startswith("mcp:launch:"):
                found.launches[where, launched] = (machine, parent), when + shift
    for pair, when in chain(said["heard"].items(), said.get("told", {}).items()):
        to, _, sender = pair.partition("\t")
        found.spoke.append((when + shift, neighbours.address(sender), (machine, to), when))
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
    old = previous.get(machine)
    data = old[1] if old and old[0] == packed else json.loads(zlib.decompress(packed))
    current[machine] = packed, data
    return data


def withdrawals(state: Path, here: str, keys: set[str]) -> set[str]:
    found: set[str] = set()
    if not keys:
        return found
    with migration_view.opened(store(state), HOOK_S) as db:
        if db:
            query = """SELECT m.what FROM json_each(?) k CROSS JOIN desk_marks m
                       ON m.what = k.value WHERE (m.over, m.seen) > (0, 0)"""
            found.update(row[0] for row in db.execute(query, (json.dumps(list(keys)),)))
    with suppress(*neighbours.broken()), neighbours.opened(state, HOOK_S) as peers:
        if peers:
            rows = peers.execute("SELECT machine, said FROM parts WHERE name = 'threads' AND machine <> ?", (here,)).fetchall()
            for machine, packed in rows:
                with suppress(*_broken()):
                    marks = decoded(_parts, _parts, machine, packed).get("desk", {}).get("marks", {})
                    found.update(k for k in keys & marks.keys() if (marks[k][1], marks[k][0]) > (0, 0))
    return found


def _while_refused(said: Row) -> Row:
    from harness_core import readings

    saved, reviews = said.get("desk", {}), said.get("readings", {})
    return {
        **{key: said[key] for key in ("made", "threads", "moved", "moving", "waits", "rested", "rested_info", "unread", "trouble") if key in said},
        "heard": {},
        "desk": {
            **{key: saved[key] for key in ("led", "left", "origins", "heirs") if key in saved},
            "marks": {key: mark for key, mark in saved.get("marks", {}).items() if not key.startswith(GOES)},
            "asks": [one for one in saved.get("asks", ()) if one["kind"] in (DONT, STUCK)],
            "stops": [dict(one, word=False, goes=False) for one in saved.get("stops", ()) if one["kind"] != WENT],
        },
        "readings": {
            "readings": [one for one in reviews.get("readings", ()) if one["state"] != readings.GO],
            "stops": [one for one in reviews.get("stops", ()) if one["stops"]],
            "waits": reviews.get("waits", ()),
        },
    }


def _others(found: World, db: sqlite3.Connection | None) -> None:
    global _parts
    current: dict[str, tuple[bytes, Row]] = {}
    if db is None:
        _parts = current
        return
    ask = """SELECT machine, number, at, said, coalesce((SELECT name FROM machines WHERE id = machine), '')
               FROM parts WHERE name = 'threads'"""
    own_snapshot = not db.in_transaction
    if own_snapshot:
        db.execute("BEGIN")
    try:
        refused: Row = migration_view.kept(db, "refused").get("refused", {})
        rows = db.execute(ask).fetchall()
        heard = dict(db.execute("SELECT id, heard FROM machines"))
        pending = db.execute("SELECT name, said FROM kept WHERE name GLOB 'open:dont:*'").fetchall()
        found.marks.update(_staged(db))
    finally:
        if own_snapshot:
            db.rollback()
    rejected = {machine for machine, parts in refused.items() if machine != found.here and "threads" in parts}
    for machine, number, at, packed, name in rows:
        found.thread_versions.add((machine, number, at))
        found.told[machine] = name, at
        try:
            said = decoded(_parts, current, machine, packed)
            _part(found, machine, at, _while_refused(said) if machine in rejected else said)
        except _broken() as exc:
            found.trouble = _TROUBLE.format(type(exc).__name__)
            found.machines[machine] = f"what it said can't be read ({type(exc).__name__})"
            found.unread.add(machine)
    _parts = current
    if pending:
        current_asks = {objection(one.sender, one.id, one.at) for one in found.asks if one.kind == DONT}
        for name, data in pending:
            if name.removeprefix("open:") not in current_asks:
                machine, row, shift = json.loads(data)
                _add(found, machine, {"asks": [row]}, shift)
    needed = {objection(one.sender, one.id, one.at) for one in found.asks if one.kind == DONT}
    if needed:
        _add(found, found.here, {"marks": _proofs(db, needed)}, 0)
    for machine in sorted(rejected & (found.told.keys() | heard.keys())):
        why = "the latest thread list was rejected"
        found.unread.add(machine)
        found.unseen.add(machine)
        found.lost[machine] = found.machines[machine] = why
        found.listed.pop(machine, None)
        name = found.told.get(machine, ("", 0))[0] or "Another machine"
        found.blind.append(f"{name}: {why}. Reports are on hold until a valid list arrives.")
    for machine, at in heard.items():
        if machine == found.here or machine not in found.machines or machine in rejected:
            continue
        found.listed[machine] = at
        if (silent := found.at - at) > neighbours.SILENT_S:
            if not found.machines[machine] and machine not in found.lost and machine not in found.unread:
                found.listed_before_silence[machine] = min(at, found.told[machine][1])
            found.machines[machine] = f"it was last heard {since(silent)} ago"


_TROUBLE: Final = "What agents on other machines have said can't be read here right now ({})."


def _broken() -> tuple[type[Exception], ...]:
    odd = ArithmeticError, AttributeError, LookupError, TypeError
    return *neighbours.broken(), zlib.error, *odd


def _origins(found: World, wait: float) -> None:
    from harness_core import words

    here = found.here
    needed = {old for _, old, _ in found.heirs}
    needed.update(found.rested)
    for _, sender, to in found.past:
        needed.update((sender, to))
    for one in (*found.lines, *found.asks):
        if not one.route and not one.sender[1].startswith(NOTICED) and (isinstance(one, Line) or one.kind == WORD):
            needed.update((one.sender, one.original or one.lead))
    needed.update(threads.follow(found.moves, who) for who in list(needed))
    needed.update(old for old in found.moves if old[0] == here and threads.follow(found.moves, old) in needed)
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
            found.blind.append("T3 cannot confirm the projects of earlier reports. They cannot name a new lead without evidence.")
        else:
            for name, place in places.items():
                if place.title:
                    found.origins[here, name] = (
                        place.title,
                        found.roots.get(place.root, ()),
                    )
    found.origins = {who: data for who, data in found.origins.items() if who[0] != here or who in needed}


_LOCAL_PROJECT: Final = "t3-project:"


def before_git(here: str, project: str) -> str:
    return _LOCAL_PROJECT + key(here, project)


def _local_projects(found: World, state: Path | None = None) -> None:
    from harness_core import words

    local = {part[1]: (when, lead) for when, part, lead in found.heirs if part[0] == PART and part[1].startswith(_LOCAL_PROJECT) and lead[0] == found.here}
    if not local:
        return
    leads = {lead for _, lead in local.values()}
    names = [who[1] for who in found.states if who[0] == found.here and (who in leads or not found.repos.get(who))]
    try:
        places = words.places_of(names, HOOK_S)
    except _broken():
        return
    taken = {part[1] for _, part, _ in found.heirs if is_project(part)}
    claims = Counter(repo for lead in leads for repo in found.repos.get(lead, ()))
    taken.update(repo for repo, count in claims.items() if count > 1)
    changes: list[tuple[str, str, float, str]] = []
    for name, place in places.items():
        part = before_git(found.here, place.project)
        if place.gone or not place.project or not place.root or part not in local:
            continue
        when, lead = local[part]
        owner = places.get(lead[1])
        if not owner or owner.gone or owner.project != place.project:
            continue
        who = found.here, name
        repos = found.repos.get(lead) or [part]
        if not found.repos.get(who):
            found.repos[who] = repos
            found.roots.setdefault(os.path.normpath(place.root), repos)
        if who == lead and taken.isdisjoint(repos):
            for repo in repos:
                changes.append((f"{PART}\t{part}", "\t".join(lead), when, f"{PART}\t{repo}"))
                found.heirs.append((when, (PART, repo), lead))
    if state and changes and neighbours.switched_on() and not (found.trouble or found.unread or found.lost):
        _first_commit(state, changes)


def _first_commit(state: Path, changes: Collection[tuple[str, str, float, str]]) -> None:
    with writing(state) as db:
        rows = json.dumps(changes)
        check = """SELECT count(DISTINCT value ->> 3) FROM json_each(?) c JOIN desk_heirs d
                   ON (d.old, d.new, d.at) = (value ->> 0, value ->> 1, value ->> 2)
                   WHERE NOT EXISTS (SELECT 1 FROM desk_heirs WHERE old = c.value ->> 3)"""
        if db.execute(check, (rows,)).fetchone()[0] != len(changes):
            return
        db.execute("INSERT INTO desk_heirs(old, new, at) SELECT value ->> 3, value ->> 1, value ->> 2 FROM json_each(?)", (rows,))
        db.execute("DELETE FROM desk_heirs WHERE old IN (SELECT value ->> 0 FROM json_each(?))", (rows,))


def world(state: Path, here: str, wait: float = 1, *, discovered: bool = False, prompt: str = "") -> World:
    from harness_core import who_hears

    found = World(here, time.time())
    try:
        with neighbours.opened(state, min(0.2, wait)) as db:
            _others(found, db)
    except _broken() as exc:
        found.trouble = _TROUBLE.format(type(exc).__name__)
    own = _own(state, found.at, wait, history=True, here=here, wanted={objection(x.sender, x.id, x.at) for x in found.asks if x.kind == DONT})
    _add(found, here, own, 0)
    _local_projects(found, state if discovered else None)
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
    if prompt:
        if not who_hears.fresh(found, prompt=prompt):
            return found
    else:
        who_hears.bring(found)
    for old in who_hears.disputes(found):
        found.moved[old] = found.now(old)
    _pieces(state, found, wait)
    if not prompt:
        _rests(found)
    _led_by(found)
    if not prompt:
        found.comparison_state = state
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
    _kept[what] = (now + _LACKS_S, mark, missing, made) if lacks(made) else (now + _KEPT_S, mark, None, made)
    return made


def glimpse(state: Path, here: str) -> World:
    return kept(
        f"desk {here}",
        state,
        lambda: world(state, here, HOOK_S),
        store(state),
        neighbours.store(state),
        lacks=lambda found: here not in found.listed,
    )


def for_prompt(state: Path, mine: Address) -> World | None:
    from harness_core import who_hears

    me = "\t".join(mine)
    with migration_view.opened(store(state), 0) as local:
        heirs = (
            local.execute("SELECT old, new, at FROM desk_heirs").fetchall()
            if local and local.execute("SELECT 1 FROM sqlite_master WHERE name='desk_heirs'").fetchone()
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
        if not one or one["number"] != versions[machine] or one["at"] != at or "threads" in kept.get("refused", {}).get(machine, {}):
            return None
        heard = found.listed[machine]
        candidates = set(one["candidates"])
        if machine == found.here:
            candidates.add(mine[1])
        one["threads"] = {name: one["threads"][name] for name in candidates if name in one["threads"]}
        _part(found, machine, at, one)
        if machine == found.here:
            _add(found, machine, {**one["desk"], "heirs": heirs}, at - one["made"])
        else:
            found.listed[machine] = heard
    _local_projects(found)
    found.moves = found.moved.copy()
    repos = set(found.repos.get(mine, ()))
    if any(mine in case.choices.values() or not repos.isdisjoint(found.repos.get(old, ())) for old, case in who_hears.disputes(found).items()):
        return world(state, mine[0], HOOK_S)
    for line in found.lines:
        who = found.now(line.sender)
        if not line.note and (who not in found.last_line or line.updated > found.last_line[who].updated):
            found.last_line[who] = line
    return found


def _led_by(world: World) -> None:
    from harness_core import who_hears

    kept: list[Ask] = []
    for ask in world.asks:
        if ask.kind == WENT and ask.lead == NOBODY and (launch := world.launches.get(ask.sender)):
            parent, told = launch
            status = world.states.get(ask.sender, world.rested.get(ask.sender))
            caller, stopped = world.continued.get(ask.sender, (NOBODY, 0.0))
            since = stopped if caller == parent and status == "completed" and 0 < stopped <= ask.when else ask.when
            if status in ("completed", "failed") and told >= since - NEAR_S and world.began.get(ask.sender, 0) >= ask.when - NEAR_S:
                text = f'The thread you launched continued after its interruption and {status}. Read its result with t3_thread_read(threadId="{ask.sender[1]}", environmentId="{ask.sender[0]}").'
                kept.append(ask._replace(id=key(ask.id, RESULT)[:6], lead=parent, text=text, meanwhile=RESULT))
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
        raise No("desk_t3_unreadable", "T3's store can't be read right now. Try again, or write to your lead with `t3_thread_send`.") from None


def me() -> Address:
    here, thread = threads.machine(), os.environ.get("T3CODE_THREAD_ID", "")
    if not here or not thread:
        raise No("desk_no_thread", "The desk belongs to threads of T3, and this is none.")
    return here, thread


def begun(names: Collection[str]) -> dict[str, tuple[str, Address | None]]:
    here = threads.machine()
    found: dict[str, tuple[str, Address | None]] = {}
    with _t3() as db:
        rows = db.execute(_ABOUT, (json.dumps([*names]),)).fetchall()
    for name, title, about_, first in rows:
        lead: Address | None = None
        machine, thread, parent, relation, made = json.loads(about_ or "[null, null, null, null, null]")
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
MADE: Final = "thread:harness-ticket:"


def remember(state: Path, names: Collection[str], now: float) -> bool:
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
            rows = [(name, "\t".join(x) if x != NOBODY else "", now) for name, x in leads.items()]
            db.execute(
                """INSERT OR IGNORE INTO desk_led(thread, lead, at)
                   SELECT value ->> 0, value ->> 1, value ->> 2 FROM json_each(?)""",
                (json.dumps(rows),),
            )
            db.execute("DELETE FROM desk_led WHERE at < ?", (now - 4 * PAST_S,))
    return bool(leads)


def _expired(state: Path, found: World, names: Collection[str]) -> None:
    now, here = found.at, found.here
    if not found.old_notices and all(word.when > now - 3 * KEPT_S for word in found.local_words):
        return

    from harness_core import board

    def current(who: Address) -> Address:
        return threads.follow(found.moves, who)

    active = {(here, name) for name in names}
    active.update(current(who) for who in (*found.rested, *found.moving))
    active.update(who for who in found.states if who[0] != here)
    active.update(current(one.sender) for one in (*found.lines, *found.asks))
    for machine, (_, said) in found.readings.items():
        active.update(current((machine, row["thread"])) for row in said.get("readings", ()))
    for machine, (shift, said) in found.boards.items():
        active.update(current((machine, row["thread"])) for kind in ("said", "handed") for row in said.get(kind, ()) if row["at"] + shift >= now - board.WORK_S)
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
                expired = [(key_, at) for key_, at, who in gone if who not in local or last[who] != at and at <= now - PAST_S]
                db.execute(
                    """DELETE FROM desk_heirs WHERE (old, at) IN
                              (SELECT value ->> 0, value ->> 1 FROM json_each(?))""",
                    (json.dumps(expired),),
                )


def above(state: Path, here: str, names: Collection[str], *, origins: Row | None = None, named: set[str] | None = None) -> set[str]:
    found = world(state, here, discovered=origins is not None)
    available = not (found.trouble or found.unread or found.lost)
    complete = available and not found.unseen
    local = {name: mark.said for name, mark in found.marks.items() if name.startswith("!local:")} if complete else {}
    peer = {name: mark.said for name, mark in found.marks.items() if name.startswith("!peer:")} if complete else {}
    closed: list[Ask] = []
    legacy: list[_Row] = []
    for one in found.asks:
        if one.kind != DONT or one.over:
            continue
        proof = objection(one.sender, one.id, one.at)
        if _resolved(found, one):
            if not complete and not found.mark(proof).seen:
                continue
            if one.sender[0] == here and one.at <= found.at - PAST_S:
                closed.append(one)
            elif not found.mark(proof).seen:
                legacy.append(_receipt(one, found.at))
        elif named is not None:
            named.add(proof)
            named.add("need:" + proof)
    if named is not None:
        named.update(name.removeprefix("need:") for name in found.marks if name.startswith("need:dont:"))
    if closed or legacy or local:
        with writing(state) as db:
            if closed:
                db.execute(
                    """UPDATE desk_asks SET over = ? WHERE kind = ? AND over = 0 AND (id, thread, at) IN
                       (SELECT value ->> 0, value ->> 1, value ->> 2 FROM json_each(?))""",
                    (found.at, DONT, json.dumps([(one.id, one.sender[1], one.at) for one in closed])),
                )
            if closed or legacy:
                _put(db, [*legacy, *(_receipt(one, found.at) for one in closed)])
            if local:
                _retire(db, local)
    if peer:
        with neighbours.writing(state) as db:
            _retire(db, peer)
    if named is not None and available:
        named.update((line.key for line in found.lines), (ask.id for ask in found.asks if ask.kind != DONT or not _resolved(found, ask)))
        if not found.unseen and not any(found.machines.values()) and any(k.startswith("low.") for k in found.marks):
            from harness_core import review_captain

            named.add("low.")
            named.update(review_captain.key(x) for x in found.lines if x.ready and found.mark(x.key).over < x.at)
    _expired(state, found, names)
    if origins is not None:
        origins.update({name: data for (machine, name), data in found.origins.items() if machine == here})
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
    title, lead = begun([mine[1]]).get(mine[1], ("", None))
    return title, lead


def state_of(world_: World, who: Address) -> str:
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
    if not world_.fresh:
        from harness_core import who_hears

        who_hears.fresh(world_)
    known = (world_.moving, world_.states, world_.rested)
    ids = sorted(who[1] for who in some if who[0] == world_.here and not any(who in one for one in known))
    found = {(world_.here, id_): "" for id_ in ids}
    with suppress(HarnessError), _t3() as db:
        for id_, state in db.execute(_CLOSED, (json.dumps(ids),)) if ids else ():
            found[world_.here, id_] = str(state or "")
    return found


def held(world_: World, who: Address) -> str:
    from harness_core import who_hears

    if (state := state_of(world_, who)) != threads.WAITS:
        why = "" if state in WORKS else who_hears.shut(world_, who)
        return why and f"gets no message now. {why}. So send nothing."
    when = "waits for a person right now"
    if who[0] != world_.here:
        when = "waited for a person when this machine last heard of them"
    return f"{when}, and reads it once they go on. So send nothing."


ROLES: Final = {"writer", "reviewer", "captain", "lead"}


def heading(title: str) -> str:
    head, _, rest = title.partition(" · ")
    role = head.casefold()
    if role not in ROLES or not rest.strip():
        return head
    parts = rest.split(" · ")
    if role == "reviewer" and " · round " in rest:
        subject = rest.partition(" · round ")[0].split(" · ")
        if len(subject) > 1 and threads.TICKET.fullmatch(subject[-1]):
            subject.pop()
        return next((part for part in subject if part.isupper()), subject[-1])
    if role == "writer":
        return next((part for part in parts if part.isupper()), parts[0])
    return parts[0]


def unit_of(title: str) -> str:
    short = heading(title).split(", ")[0].split(": ")[0].strip()
    return threads.one_line(short, 60)


def clean(text: str, what: str, most: int = LETTERS, more: str = "", *, literal: bool = False) -> str:
    from harness_core import credential_text

    said = text if literal else threads.one_line(text, len(text) + 1)
    if not said.strip():
        raise No("desk_empty", f"Say {what} in a few words.")
    wrong: list[No] = []
    if any(found.sure for found in credential_text.find(said)):
        wrong.append(No("desk_secret", f"This looks like a password or a key, in {what}. It goes to other machines, so leave it out."))
    if literal and not text.isprintable():
        wrong.append(No("desk_multiline", f"Keep {what} on one printable line."))
    if len(said) > most:
        wrong.append(No("desk_too_long", f"Keep {what} to {most} letters, it has {len(said)}. {more}".strip()))
    if wrong:
        raise No(wrong[0].code, "\n".join(one.said for one in wrong))
    return said


def address(machine: str, thread: str) -> Address:
    found = machine.strip(), thread.strip()
    if not all(map(_ID.fullmatch, found)):
        raise No("desk_no_such_thread", f"{threads.one_line(' '.join(found), 120)} is no thread: name it with its ID, as in the address of a message.")
    return found


def tell_each(state: Path, world_: World, now: float, by: str, said: Mapping[Address, dict[str, tuple[str, float]]]) -> bool:
    before: defaultdict[str, Row] = defaultdict(dict)
    for line in world_.lines:
        if line.sender[0] == world_.here and line.sender[1].startswith(by):
            before[line.sender[1]][line.unit] = line.text, line.at
    new = {by + key(*to): (to, {unit: (threads.one_line(text, LETTERS), at) for unit, (text, at) in its.items()}) for to, its in said.items()}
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
    request_share(state, now)


def request_share(state: Path, now: float) -> bool:
    try:
        if neighbours.wants(state, str(Path.home()), now):
            neighbours.begin()
    except neighbours.broken():
        return False
    return True


def _withdraws(text: str, unit: str, tip: str) -> bool:
    commit = r"\b[0-9a-f]{7,40}\b"
    if any(not tip.startswith(ref) for ref in re.findall(commit, text.casefold())):
        return False
    if re.match(r"I (?:withdraw|withdrew) " + re.escape(unit) + r"(?:\.(?: |$)|$)", text, re.I):
        return True
    text = text.casefold().replace("’", "'").removesuffix(".")
    if re.search(r"""["“”‘`]|(?<!\w)'|\b(?:if|example|hypothetical)\b""", text):
        return False

    order = r"(?:do not|don't) (?:review or )?(?:land|merge) "
    if re.match(commit + " ", text):
        return bool(re.fullmatch(order + r"it(?:[.:] .*\b(?:joined|replaced|superseded|new commit)\b.*)?", text.partition(". ")[2]))

    declaration = re.match(r"(?:withdrawn|dropped|stopped|taken back)(?: by [\w' -]+|, [\w -]+)?[.:] ", text)
    if not declaration:
        return bool(re.fullmatch(order + commit, text))
    scope = text[declaration.end() :]
    first, last = scope.partition(". ")[0], scope.rpartition(". ")[2]
    if re.fullmatch(order + commit, first) or re.fullmatch(order + commit, last):
        return True
    destination = r"(?:live|(?:on|onto|to) (?:main|the main line))"
    if re.fullmatch(commit + " is not to go " + destination, first):
        return True
    if re.fullmatch(r"nothing of (?:it|this (?:submission|hand-in)) (?:goes|will go) " + destination, first):
        return True
    return bool(re.fullmatch(r"the commits stay out(?:, nothing (?:is )?left to do)?", last))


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
    thread, to = mine[1], "\t".join(lead)
    route = "" if directed is None else ONCE if directed else FOLLOW
    report = FOLLOW if naming else route
    place = unit + NOTE * (report == ONCE and not ready)
    with writing(state, wait) as db:
        first = directed is False and text and not db.execute("SELECT 1 FROM desk_lines WHERE thread = ? LIMIT 1", (thread,)).fetchone()
        if naming:
            leads_now(db, naming, naming.now(lead), [mine], now)
        if text:
            columns = {row[1] for row in db.execute("PRAGMA table_info(desk_lines)")}
            for name in ("asked", "seen", "different", "route", "ticket", "progress", "progress_file"):
                if name not in columns:
                    db.execute(f"ALTER TABLE desk_lines ADD COLUMN {name} TEXT NOT NULL DEFAULT ''")
            for name in ("said", "reported"):
                if name not in columns:
                    db.execute(f"ALTER TABLE desk_lines ADD COLUMN {name} REAL NOT NULL DEFAULT 0")
        save = bool(text)
        if text and not ready and report != ONCE and tip:
            hand = db.execute(
                """SELECT tip, lead, route, at, progress, progress_file, reported FROM desk_lines
                   WHERE thread = ? AND unit = ? AND at > ? AND (ready OR (tip = ? AND at >= ?))""",
                (thread, unit, now - KEPT_S, tip, now),
            ).fetchone()
            if hand:
                revision, recipient, sent, at, previous, previous_file, reported = hand
                if now <= max(at, reported):
                    save = False
                elif revision == tip and sent == ONCE and recipient != to:
                    place, report = unit + NOTE, ONCE
                elif revision == tip and not _withdraws(text, unit, tip):
                    save = False
                    if (previous, previous_file) != (text, file):
                        db.execute(
                            "UPDATE desk_lines SET progress = ?, progress_file = ?, reported = ? WHERE thread = ? AND unit = ?",
                            (text, file, now, thread, unit),
                        )
        if save:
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
                ),
            )
        rows = [(thread, unit, to, kind, what, meanwhile) for kind, (what, meanwhile) in (asks or {}).items()]
        past = [(thread, place, to, report or ("ready" if ready else "report"))] if text else []
        ids = _record(db, now, rows, past, route)
    if first:
        from harness_core import leading

        with suppress(*_broken()):
            leading.reported(state, mine, lead, now)
    return ids


type _Question = tuple[str, str, str, str, str, str]


def _question_ids(db: sqlite3.Connection, many: int) -> list[str]:
    draw = token_hex(6 * many)
    candidates = list(dict.fromkeys(draw[i : i + 6] for i in range(0, len(draw), 6)))
    free = "SELECT value FROM json_each(?) WHERE value NOT IN (SELECT id FROM desk_asks) AND value NOT IN (SELECT what FROM desk_marks) LIMIT ?"
    ids = [id_ for (id_,) in db.execute(free, (json.dumps(candidates), many))]
    if len(ids) != many:
        raise sqlite3.IntegrityError("Not enough distinct question IDs")
    return ids


def _record(db: sqlite3.Connection, now: float, rows: list[_Question], past: list[tuple[str, str, str, str]], route: str = "") -> list[str]:
    ids = _question_ids(db, len(rows)) if rows else []
    if rows:
        for id_, (thread, unit, to, kind, _, _) in zip(ids, rows, strict=True):
            past.append((thread, unit, to, f"{route}:{id_}" if route else kind))
        db.execute(
            """INSERT INTO desk_asks(id, thread, unit, lead, kind, text, meanwhile, at, over)
               SELECT value ->> 0, value ->> 1, value ->> 2, value ->> 3, value ->> 4, value ->> 5, value ->> 6, ?, 0 FROM json_each(?)""",
            (now, json.dumps([(id_, *row) for id_, row in zip(ids, rows, strict=True)])),
        )
    if past:
        db.execute(
            """INSERT INTO desk_past(at, thread, unit, lead, kind)
               SELECT ?, value ->> 0, value ->> 1, value ->> 2, value ->> 3 FROM json_each(?)""",
            (now, json.dumps(past)),
        )
    db.execute(
        """DELETE FROM desk_past WHERE at < ? AND (instr(kind, ':') = 0 OR (at < ? AND NOT EXISTS (
               SELECT 1 FROM desk_asks a WHERE a.id = substr(desk_past.kind, instr(desk_past.kind, ':') + 1)
               AND a.at = desk_past.at AND a.kind = ? AND a.over = 0)))""",
        (now - 3 * KEPT_S, now - PAST_S, DONT),
    )
    db.execute(
        "DELETE FROM desk_lines WHERE at < ? AND (thread NOT GLOB ? OR thread GLOB ?)",
        (now - KEPT_S, NOTICED + "*", NOTICED + LED + "*"),
    )
    db.execute("DELETE FROM desk_asks WHERE at < ? AND (kind <> ? OR over <> 0)", (now - PAST_S, DONT))
    return ids


class Question(NamedTuple):
    lead: Address
    unit: str
    kind: str
    text: str


def questions(state: Path, now: float, by_sender: Mapping[str, Question]) -> bool:
    if not by_sender:
        return False
    with writing(state) as db:
        old: defaultdict[str, list[tuple[str, str, str]]] = defaultdict(list)
        for sender, id_, lead, text in db.execute(
            "SELECT thread, id, lead, text FROM desk_asks WHERE over = 0 AND at > ? AND thread IN (SELECT value FROM json_each(?))",
            (now - PAST_S, json.dumps(list(by_sender))),
        ):
            old[sender].append((id_, lead, text))
        close: list[str] = []
        rows: list[_Question] = []
        for sender, one in by_sender.items():
            to = "\t".join(one.lead)
            before = old.get(sender, [])
            if len(before) == 1 and before[0][1:] == (to, one.text):
                continue
            close.extend(id_ for id_, _, _ in before)
            if one.text:
                rows.append((sender, one.unit, to, one.kind, one.text, ""))
        if close:
            db.execute("UPDATE desk_asks SET over = ? WHERE id IN (SELECT value FROM json_each(?))", (now, json.dumps(close)))
        if rows:
            _record(db, now, rows, [])
    return bool(rows or close)


def reports(db: sqlite3.Connection, sender: str, lead: Address | None, lines: Mapping[str, tuple[str, float]]) -> None:
    _reports(db, [sender], {sender: (lead, lines)} if lead and lines else {})


def _reports(db: sqlite3.Connection, senders: Collection[str], current: Mapping[str, tuple[Address, Mapping[str, tuple[str, float]]]]) -> None:
    db.execute("DELETE FROM desk_lines WHERE thread IN (SELECT value FROM json_each(?))", (json.dumps([*senders]),))
    if current:
        rows = [(sender, unit, "\t".join(lead), text, at) for sender, (lead, lines) in current.items() for unit, (text, at) in lines.items()]
        db.execute(
            """INSERT INTO desk_lines(thread, unit, lead, ready, text, unchecked, branch, tip, file, at)
               SELECT value ->> 0, value ->> 1, value ->> 2, 0, value ->> 3, '', '', '', '', value ->> 4 FROM json_each(?)""",
            (json.dumps(rows),),
        )


def renew(state: Path, thread: str, unit: str, tip: str, lead: Address, now: float, wait: float = 5) -> None:
    with writing(state, wait) as db:
        ask = "UPDATE desk_lines SET at = ?, lead = ? WHERE thread = ? AND unit = ? AND tip = ? AND ready"
        db.execute(ask, (now, "\t".join(lead), thread, unit, tip))


def close(state: Path, world_: World, mine: Address, id_: str, now: float) -> None:
    _, asks = world_.said_by(mine)
    found = next((ask for ask in asks if ask.id == id_ and world_.open(ask)), None)
    if not found:
        raise No(
            "desk_not_yours",
            f"Nothing open of yours is called {id_}. `harness desk` shows what is.",
        )
    if found.sender != mine:
        _resolve(state, found, "", now)
        tell(state, mine[1], [f"answered:{id_}"], now)
        return
    with writing(state) as db:
        db.execute("UPDATE desk_asks SET over = ? WHERE id = ? AND at = ?", (now, id_, found.at))
        if found.kind == DONT:
            _put(db, [_receipt(found, now)])


type _Row = tuple[str, float, float, str, float]


def _resolve(state: Path, ask: Ask, text: str, now: float) -> None:
    rows = [(ask.id, ask.at, ask.at, text, now)]
    if ask.kind == DONT:
        rows.append(_receipt(ask, now))
    _set(state, rows)


def _put(db: sqlite3.Connection, rows: Collection[_Row]) -> None:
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
    db.execute(
        """INSERT OR REPLACE INTO kept(name, at, said)
           SELECT what, over, '1' FROM desk_marks WHERE what GLOB 'dont:*' AND at < ?""",
        (old,),
    )
    legacy = db.execute(
        """SELECT what, over FROM desk_marks
           WHERE length(what) = 6 AND what NOT GLOB '*[^0-9a-f]*' AND seen = over AND over > 0 AND at < ? AND (what, over) NOT IN
             (SELECT substr(what, 6, 6), over FROM desk_marks WHERE what GLOB 'dont:*')""",
        (old,),
    )
    stage_answers(db, "!local:", {f"dont:{id_}:{float(at).hex()}": at for id_, at in legacy})
    db.execute("DELETE FROM desk_marks WHERE at < ? AND what NOT GLOB ?", (old, HANDOVER + "*"))


def _set(state: Path, rows: Collection[_Row], wait: float = 5) -> None:
    if rows:
        with writing(state, wait) as db:
            _put(db, rows)


def note(state: Path, names: Collection[str], now: float, wait: float = 5) -> None:
    _set(state, [(name, now, 0.0, "", now) for name in names], wait)


_REFERENCE: Final = re.compile(r"([0-9a-f]{6})\.([0-9]{1,12}\.[0-9]{1,16})\.[0-9a-f]{16}")


def answer_id(sender: Address, lead: Address, kind: str, id_: str, at: float) -> str:
    identity = key("\t".join((*sender, *lead, kind)), f"{id_}.{float(at)}")
    return f"{id_}.{float(at)}.{identity}"


def answer_reference(ask: Ask) -> str:
    if ask.kind not in KINDS or not re.fullmatch("[0-9a-f]{6}", ask.id):
        return ask.id
    return answer_id(ask.sender, ask.original or ask.lead, ask.kind, ask.id, ask.at)


def answer_number(reference: str) -> str:
    return match[1] if (match := _REFERENCE.fullmatch(reference)) else ""


def _pending(id_: str, sender: Address | None = None) -> No:
    origin = f" from {sender[0]} ({sender[1]})" if sender else ""
    return No(
        "desk_answer_pending",
        f"Answer pending for {id_}{origin}. No answer was saved or sent. Run `harness desk` after the desks update, "
        "check the sender and question, then use the full answer command shown there.",
    )


def open_ask(world_: World, lead: Address, id_: str) -> Ask:
    reference = _REFERENCE.fullmatch(id_)
    short_id = reference[1] if reference else id_
    matches = [ask for ask in world_.of(lead)[1] if ask.id == short_id]
    if matches and not reference and matches[0].kind not in KINDS:
        return matches[0]
    if matches:
        found = next((ask for ask in matches if not reference or answer_reference(ask) == id_), None)
        if not found or found.called:
            raise _pending(short_id)
        if sum(ask.id == short_id and not ask.over and (ours(found) or world_.open(ask)) for ask in world_.asks) > 1:
            if reference and found.kind in (WORD, STUCK) and not ours(found):
                return found
            raise No(
                "desk_answer_pending",
                f"Answer pending. Several open questions share {short_id}. No answer was saved or sent. "
                "Check the senders in `harness desk`. Use the full command for an agent's ordinary question. "
                "Otherwise wait for a unique number after the other requests are withdrawn or the desk updates.",
            )
        if not reference and (notice := _in_message(world_, lead, short_id)) and notice.id != answer_reference(found):
            raise _pending(short_id)
        return found
    if not world_.mark(id_).over and not any(ask.id == short_id for ask in world_.asks):
        if (notice := _in_message(world_, lead, short_id)) and not world_.mark(notice.id).over:
            if notice.kind == DONT or reference and notice.id != id_:
                raise _pending(short_id)
            return notice
        if reference:
            raise _pending(short_id)
    raise No("desk_not_open", f"Nothing on your desk that is open is called {id_}. `harness desk` shows what is.")


def _in_message(world_: World, lead: Address, id_: str) -> Ask | None:
    if lead[0] != world_.here or not lead[1] or not re.fullmatch(r"[0-9a-f]{6}", id_):
        return None
    begin = datetime.fromtimestamp(time.time() - _ASKED_S, UTC).isoformat()[:19]
    try:
        with _t3() as db:
            rows = db.execute(_ASKED, (lead[1], begin, f"desk answer {id_}")).fetchall()
    except No as exc:
        raise _pending(id_) from exc
    if not rows:
        return None
    if len(rows) != 1:
        raise _pending(id_)
    text, machine, far, near, title = json.loads(rows[0][0])
    if any(value is not None and not isinstance(value, str) for value in (machine, far, near, title)):
        raise _pending(id_)
    sender = machine or world_.here, far or near or ""
    if not is_thread(sender) or sender == lead or bool(machine) != bool(far) or far and near and far != near:
        raise _pending(id_)
    refs = re.findall(rf"\(harness desk answer ({id_}[^)]*)\)", text)
    if len(refs) != 1 or not (ref := _REFERENCE.fullmatch(refs[0])):
        raise _pending(id_, sender)
    at = float(ref[2])
    kind = next((kind for kind in KINDS if answer_id(sender, lead, kind, id_, at) == ref[0]), "")
    if not kind:
        raise _pending(id_)
    unit = unit_of(title or world_.titles.get(sender, ("",))[0]) or "Whoever asked"
    said = threads.one_line(text.partition(f"(harness desk answer {ref[0]})")[0], LETTERS)
    return Ask(ref[0], sender, unit, lead, kind, said, "", at, 0, at)


def ours(ask: Ask) -> bool:
    return not is_thread(ask.sender)


def is_thread(who: Address) -> bool:
    return bool(_THREAD.match(who[1]))


_OWN: Final = "own:"


def _itself(line: Line) -> str:
    return f"{_OWN}{line.key}.{line.tip}"


def made(state: Path, line: Line, repo: str, sure: bool, now: float) -> None:
    _set(state, [(_itself(line), now, 0.0 if sure else now, repo, now)])


def repo_of(world_: World, line: Line) -> str:
    return world_.mark(_itself(line)).said


def landed(state: Path, lines: Collection[Line], now: float) -> None:
    _set(state, [(x.key, 0.0, x.at, LANDED, now) for x in lines])


def _landing_check(line: Line, seen: float, at: float) -> str:
    return key(line.short, f"{line.tip} {float(seen)} {float(at)}")


def _release_check(state: Path, repo: Path, identity: str, runs: running.Runs) -> str:
    from harness_core import change_page, paths

    if not runs.history_only:
        native, _ = change_page.histories(paths.resolve(state_dir=str(state)), repo, identity)
        with suppress(OSError):
            info = native.stat()
            return key(f"{info.st_ino} {info.st_mtime_ns}", f"{runs.at} {runs.versions}")
    return ""


def _releases(history: Sequence[live.Run], runs: running.Runs, positions: Mapping[str, int], now: float) -> dict[float, tuple[str, float]]:
    from harness_core import live

    if not history or history[-1].ended != runs.at or runs.versions != ((history[0].old, 0.0), *((one.new, one.seen_at) for one in history)):
        return {}
    observed: dict[float, tuple[str, float]] = {}
    following, until = "", math.nextafter(now, math.inf)
    for one in reversed(history):
        if one.state != live.LIVE or one.unsure or not 0 < one.at <= one.seen_at <= one.ended < until:
            return {}
        if (following and one.new != following) or positions.get(one.old, -1) <= positions.get(one.new, math.inf):
            return {}
        if one.away or one.outstanding or one.diverged or one.missed or (one.was.keys() | set(one.had)) - one.places.keys():
            return {}
        if set(one.places.values()) - {one.new} or set(one.was.values()) - {one.old}:
            return {}
        observed[one.ended] = one.new, until
        following, until = one.old, one.seen_at
    return observed


def _after_release(repo: Path, missed: Mapping[Line, Mark], observed: Mapping[float, tuple[str, float]], positions: Mapping[str, int]) -> set[Line]:
    from harness_core import older_git, parity
    from harness_core.leak.repository import lines

    wanted = {x: observed[m.seen][0] for x, m in missed.items() if m.said == LIVE and m.seen in observed and m.first < observed[m.seen][1]}
    if not wanted:
        return set()
    raw = parity.read(repo, "rev-list", "--no-walk", "--parents", "--stdin", data=lines([x.tip for x in wanted]))
    parents = {tip: rest for tip, *rest in map(str.split, raw.decode().splitlines())}
    wanted = {x: base for x, base in wanted.items() if parents.get(x.tip) == [base]}
    names = older_git.files_of(repo, {x.tip for x in wanted})
    changed: dict[str, int] = {}
    depth = max((positions[base] for x, base in wanted.items() if names.get(x.tip)), default=0)
    if depth:
        later = older_git.line_of(repo, next(iter(positions)), depth)
        if len(later) != depth:
            return set()
        for n, (oid, _, paths) in enumerate(later):
            if positions.get(oid) != n:
                return set()
            for path in paths:
                changed.setdefault(path, n)
    return {x for x, base in wanted.items() if names.get(x.tip) and all(changed.get(p, depth) >= positions[base] for p in names[x.tip])}


def _reported(db: sqlite3.Connection, here: str, identity: str, remote: Mapping[Line, Mark]) -> set[Line]:
    from harness_core import neighbours_list

    now = time.time()
    refused = migration_view.kept(db, "refused").get("refused", {})
    heard = dict(db.execute("SELECT id, heard FROM machines"))
    current: dict[tuple[Address, str, float, str], float] = {}
    closed = set[str]()
    origins = {x.sender[0] for x in remote}
    keys = {x.key for x in remote}
    for part in neighbours_list.parts(db, neighbours_list.THREADS):
        machine, said = part.machine, part.said
        if machine == here:
            continue
        marks = said["desk"].get("marks", {})
        closed.update(k for k in keys & marks.keys() if marks[k][1])
        if machine not in origins or said["trouble"] or NO_DESK in said["unread"] or "threads" in refused.get(machine, {}):
            continue
        at = said["made"] + part.shift
        if not now - neighbours.SILENT_S <= at <= now or heard.get(machine, 0) < now - neighbours.SILENT_S:
            continue
        origin = World(here, now)
        _add(origin, machine, said["desk"], part.shift)
        for line in origin.lines:
            own = origin.mark(_itself(line))
            if line.ready and own.said == identity and own.seen > own.over and line.sender[1] not in said["moved"]:
                current[line.sender, line.unit, line.at, line.tip] = at
    return {x for x, mark in remote.items() if x.key not in closed and current.get((x.sender, x.unit, x.at, x.tip), 0) >= mark.first}


def _unlanded(
    state: Path,
    repo: Path,
    identity: str,
    head: older_git.Version,
    record: Row,
    missed: Mapping[Line, Mark],
    found: World,
    runs: running.Runs,
    positions: Mapping[str, int],
) -> set[str] | None:
    from harness_core import files, landing, live, older_git, own_changes, parity, paths, running, who_has

    if parity.history_cut(repo) or own_changes.identity(repo) != identity:
        return
    config = paths.resolve(state_dir=str(state))
    source = landing.of(config, repo)
    if not source.ref or isinstance(source, landing.Pulls) or not live.goes_by_itself(source.how):
        return
    candidates = {x for x, m in missed.items() if m.said == LANDED}
    history = list[live.Run]()
    native = bool(source.how.seen) and not (source.how.staging or source.how.via)
    if len(candidates) < len(missed) and native:
        history = live.runs(config, repo)
        candidates.update(_after_release(repo, missed, _releases(history, runs, positions, found.at), positions))
    if not candidates:
        return
    with ExitStack() as stack:
        stack.enter_context(files.exclusive_lock(source.folder / "landing.lock", timeout_s=0))
        if native:
            stack.enter_context(files.exclusive_lock(source.folder / "runs.lock", timeout_s=0))
        remote = {x: missed[x] for x in candidates if x.sender[0] != found.here}
        if remote:
            peers = stack.enter_context(neighbours.writing(state, HOOK_S))
            candidates.difference_update(remote.keys() - _reported(peers, found.here, identity, remote))
        if not candidates:
            return
        db = stack.enter_context(writing(state, HOOK_S))
        latest = landing.of(config, repo)
        if latest.how != source.how or latest.kept != record or not live.mine(config, latest.how):
            return {x.short for x in candidates}
        if history and live.runs(config, repo) != history:
            return
        if any(missed[x].said == LANDED for x in candidates) and running.of(state, repo, older_git.Version(""), identity=identity) != runs:
            return
        if who_has.commits_of(repo, [source.ref, head.ref]) != [head.tip, head.tip]:
            return
        rows = [(x.sender[1], x.unit, x.tip, x.at, _itself(x), x.key, m.seen, m.first, m.said, x in remote) for x, m in missed.items() if x in candidates]
        db.execute(
            """DELETE FROM desk_marks WHERE what IN (
                 SELECT m.what FROM json_each(?) j
                 LEFT JOIN desk_lines l ON l.thread = j.value ->> 0 AND l.unit = j.value ->> 1
                 LEFT JOIN desk_marks own ON own.what = j.value ->> 4
                 JOIN desk_marks m ON m.what = j.value ->> 5 AND m.said = j.value ->> 8
                 WHERE m.over = j.value ->> 3 AND m.seen = j.value ->> 6 AND m.at = j.value ->> 7
                   AND CASE WHEN j.value ->> 9 THEN l.thread IS NULL AND own.what IS NULL
                            ELSE l.ready AND l.tip = j.value ->> 2 AND l.at = m.over AND own.said = ?
                                 AND (m.said = ? OR own.seen > own.over) END
            )""",
            (json.dumps(rows), identity, LANDED),
        )


def went_live(state: Path, repos: Mapping[str, Row], seen: Row, now: float) -> Row:
    from harness_core import landing, older_git, parity, running, who_has

    found = world(state, threads.machine())
    waits: defaultdict[str, dict[str, Line]] = defaultdict(dict)
    all_ = [about["id"] for about in repos.values()]
    lands = landing.by_itself(state, all_)
    for x in found.lines:
        its, mark = found.mark(_itself(x)), found.mark(x.key)
        sure = its.said and its.seen > its.over
        waiting = mark.over < x.at or mark.said in (RUNS if sure else (LANDED,))
        if x.ready and x.tip and waiting and (sure or mark.over >= x.at or found.read(x)):
            for id_ in [its.said] if its.said else found.repos.get(found.now(x.sender)) or all_:
                waits[id_][x.short] = x

    def one(git: str, about: Row) -> tuple[list[list[str]], list[str]]:
        mine, part = waits.get(about["id"], {}), f"live.{about['id'][:16]}."
        said_ = [x for x in found.asks if x.sender[0] == found.here and x.sender[1].startswith(part) and not x.over]
        repo = Path(git).parent if Path(git).name == ".git" else Path(git)
        runs = running.of(state, repo, older_git.Version(""), identity=about["id"]) if mine or said_ else None
        gone = [x.id for x in said_ if runs and runs.versions and x.when < runs.versions[-1][1]]
        record = lands.get(about["id"], {})
        came = cast(dict[str, str], record.get("came_as", {}))
        begins = record.get("since", math.inf)
        heads = [*about["lines"], *([runs.tip] if runs and runs.sees else []), *[*came.values()][-1:]]
        at, known = seen.get(git, ([], []))
        inferred: dict[str, str] = {}
        release = ""
        if found.here and record and runs and runs.sees and runs.tip:
            release = _release_check(state, repo, about["id"], runs)
            returned = {*record.get("back", {}), *record.get("replaced", ())}
            for name, x in mine.items():
                mark = found.mark(x.key)
                if x.said < begins or mark.over != x.at or not 0 < mark.seen <= runs.at or repo_of(found, x) != about["id"] or x.tip in returned:
                    continue
                if mark.said == LANDED and x.sender[0] == found.here:
                    inferred[name] = _landing_check(x, mark.seen, mark.first)
                elif mark.said == LIVE and release and mark.seen <= mark.first:
                    machine = x.sender[0]
                    if machine != found.here:
                        heard = found.told.get(machine, ("", 0))[1]
                        if heard < mark.first or heard < found.at - neighbours.SILENT_S or found.machines.get(machine) or machine in found.lost:
                            continue
                    inferred[name] = key(release, _landing_check(x, mark.seen, mark.first))

        @cache
        def may_correct() -> bool:
            from harness_core import live, paths

            return live.mine(paths.resolve(state_dir=str(state)), live.plan(repo))

        def check_key(name: str) -> str:
            if name not in inferred:
                return name
            return f"mine:{inferred[name]}" if may_correct() else inferred[name]

        prior = set(known) if at == heads else set[str]()
        checked = {name for name in mine if check_key(name) in prior}
        new = sorted((x for id_, x in mine.items() if id_ not in checked), key=lambda x: x.when, reverse=True)[:40]
        checked.update(x.short for x in new)

        def result() -> tuple[list[list[str]], list[str]]:
            return [heads, sorted(checked | {check_key(name) for name in inferred.keys() & checked})], gone

        full = dict(zip(new, who_has.commits_of(repo, [x.tip for x in new]), strict=True)) if new else {}
        if not runs or not any(full.values()) or not (published := older_git.version(repo)).tip:
            return result()
        live = published.tip
        itself = {oid: n for n, oid in enumerate(parity.read(repo, "rev-list", "--first-parent", live).decode().split())}
        said_new = {x for x in full if found.mark(_itself(x)).said}
        squashed = [oid for oid in full.values() if came.get(oid)]
        here = dict(zip(squashed, who_has.commits_of(repo, [came[oid] for oid in squashed]), strict=True)) if squashed else {}
        full = {x: here.get(oid) or oid for x, oid in full.items() if x in said_new or oid not in itself}
        tips = {*full.values()} - {""}
        known_ = {oid for x, oid in full.items() if x.said >= begins}
        sees, version = bool(runs.tip) or not runs.sees, runs.tip or live
        on = _on(repo, tips, live, now, known_)
        there = on if version == live else _on(repo, on, version, now, known_)
        there = {oid for oid in there if not running.taken_back(repo, oid, version)}
        back = {oid for oid in on - there if running.taken_back(repo, oid, live)}
        rows, when = list[_Row](), running.looked(runs, live)
        missed = dict[Line, Mark]()
        for x, oid in full.items():
            mark = found.mark(x.key)
            before = mark.said if mark.over >= x.at else ""
            said = LIVE if sees and oid in there else BACK if oid in back else LANDED if oid in on else ""
            if said and said != before and (when >= mark.seen if before else said != BACK):
                rows.append((x.key, when, x.at, said, now))
                if said == LANDED and when and x.said >= begins and x.sender[0] == found.here:
                    inferred[x.short] = _landing_check(x, when, now)
                elif said == LIVE and when and x.said >= begins and release:
                    inferred[x.short] = key(release, _landing_check(x, when, now))
            elif not said and x.short in inferred and oid == x.tip and not found.dropped(x):
                if oid not in came and oid not in record.get("merged", ()) and oid not in record.get("numbers", {}):
                    missed[x] = mark
        _set(state, rows)
        if missed and runs.tip in itself and record.get("watch", live) in itself and live in about["lines"] and may_correct():
            retry = _unlanded(state, repo, about["id"], published, record, missed, found, runs, itself)
            for name in retry or ():
                del inferred[name]
        return result()

    now_: Row = {git: seen[git] for git in repos if git in seen}
    gone: list[str] = []
    order = sorted(repos, key=lambda git: (git < seen.get("next", ""), git))
    for git in order:
        try:
            now_[git], closed = one(git, repos[git])
        except (*neighbours.broken(), TypeError, LookupError):
            now_["next"] = order[1] if git == order[0] and len(order) > 1 else git
            break
        gone.extend(closed)
    if gone:
        with writing(state) as db:
            db.execute("UPDATE desk_asks SET over = ? WHERE id IN (SELECT value FROM json_each(?))", (now, json.dumps(gone)))
    return now_


def _on(repo: Path, tips: Collection[str], line: str, now: float, known: Collection[str] = ()) -> set[str]:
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
    mine = {one for tip, its in own.items() if tip not in known and len(its) <= _LONG for one in its}
    came = own_changes.copies(repo, [line], now)
    names = {one: came[x.key] for one, x in own_changes.left(repo, mine).items() if x.key in came}
    pairs = {(one, line) for one in mine} | {*names.items()}
    has = older_git.stands_there(repo, pairs, without=older_git.deleted(repo, line, _DAYS))
    there = {one for (one, _), (n, many) in has.items() if (2 * n >= many if many >= _FEW else n == many)}
    anew = {tip for tip, its in own.items() if tip not in known and its and its <= there and sum(has[one, line][1] for one in its) >= 2 * _FEW}
    return {*tips} - own.keys() | anew | parity.patch_matches(repo, line, own.keys() - anew)


_FEW, _DAYS, _LONG = 5, 30, 100


def _can_receive(world_: World, ask: Ask, now: float) -> bool:
    source = ask.sender[0]
    if source == world_.here:
        return True
    if world_.trouble or world_.machines.get(source) or source in world_.lost or source in world_.unread or source in world_.unseen:
        return False
    if source not in world_.told:
        return bool(_REFERENCE.fullmatch(ask.id))
    last = min(world_.listed.get(source, 0), world_.told[source][1])
    return "!" + _SCOPED_REPLIES + source in world_.marks and 0 < last <= max(now, world_.at) <= last + neighbours.SILENT_S


def answer(state: Path, world_: World, lead: Address, id_: str, text: str, now: float) -> Ask:
    found = open_ask(world_, lead, id_)
    if found.kind in (WORD, STUCK):
        name = answer_reference(found)
        if not _REFERENCE.fullmatch(name):
            raise _pending(id_, found.sender)
        if not _can_receive(world_, found, now):
            raise No(
                "desk_answer_pending",
                f"Answer pending for {found.unit} from {found.sender[0]} ({found.sender[1]}). No answer was saved or sent. "
                "After the sender's machine updates Harness and shares its desk, run `harness desk` and retry the full answer command.",
            )
        _resolve(state, found._replace(id=name), text, now)
    else:
        _resolve(state, found, text, now)
    return found


def take(state: Path, world_: World, lead: Address, names: Collection[str], now: float) -> tuple[list[Line], list[str]]:
    lines = [line for line in world_.latest(lead) if not world_.dealt(line)]
    found = [line for line in lines if line.unit in names or line.key in names]
    lost = sorted(set(names) - {line.unit for line in found} - {x.key for x in found})
    if not found:
        raise No("desk_no_line", f"No line on your desk is called {', '.join(lost)}. `harness desk` shows them.")
    rows = [(line.key, line.at, line.at, "", now) for line in found]
    rows += [(f"taken:{x.key}", x.at, x.at, "", now) for x in found if x.sender[1].startswith(NOTICED)]
    _set(state, rows)
    return found, lost


def seen(
    state: Path,
    lead: Address,
    lines: Collection[Line],
    asks: Collection[Ask],
    now: float,
) -> None:
    done = _Shown()
    done.read(lead, lines, asks, now)
    done.write(state, now)


@dataclass
class _Shown:
    rows: list[_Row] = field(default_factory=list[_Row])
    told: list[tuple[str, str]] = field(default_factory=list[tuple[str, str]])
    began: set[str] = field(default_factory=set[str])

    def read(self, lead: Address, lines: Collection[Line], asks: Collection[Ask], now: float) -> None:
        both = (*lines, *asks)
        self.rows += [(one.key, one.at, 0.0, "", now) for one in lines if one.ready or not one.reported]
        self.rows += [(one.id, one.at, 0.0, "", now) for one in asks]
        self.rows += [(read_by(one, lead), one.at, 0.0, "", now) for one in both]
        self.began |= {lead[1]} if both else set()

    def tell(self, thread: str, what: Collection[str]) -> None:
        self.told += [(thread, one) for one in what]

    def write(self, state: Path, now: float, wait: float = 5, text: str = "") -> None:
        if not self.rows and not self.told:
            return
        with writing(state, wait, reads=bool(text)) as db:
            if self.rows:
                _put(db, self.rows)
                add = "INSERT OR IGNORE INTO desk_began(thread, at) VALUES(?, ?)"
                db.executemany(add, [(lead, now) for lead in self.began])
            _tell(db, self.told, now)
        if self.rows and not (text and migration_view.later is not None):
            with suppress(migration_view.Late):
                spread(state, now)


def is_project(who: Address) -> bool:
    return who[0] == PART and who[1] not in PARTS


def project_repos(root: Path) -> tuple[set[str], list[str]]:
    from harness_core import own_changes, parity

    inside = [repo for repo, _ in own_changes.checkouts(root)]
    named, broken = parity.apart(inside, own_changes.identity)
    return {*named.values()} - {""}, [threads.one_line(str(repo), 200) for repo in broken]


def project_there(mine: Address, now: float) -> tuple[str, set[str], list[str]]:
    look = threads.look(now)
    one = next((one for one in look.threads if one.id == mine[1]), None) if look else None
    root = Path(one.root) if one and one.root else Path.cwd()
    repos, unread = project_repos(root)
    if not repos:
        why = f"{', '.join(unread)} can't be read" if unread else f"{root} has no repository with a commit"
        raise No("desk_no_repository", f"{why}, so no other machine would know which project that is.")
    return one.project if one else root.name, repos, unread


def leads(state: Path, world_: World, mine: Address, parts: Collection[str], now: float) -> set[Address]:
    its = [(PART, one) for one in parts]
    had = {who for one in its if (who := world_.now(one)) != one}
    if any(map(pending_handover, had)):
        raise No("desk_conflict", "This project has disputed leadership. An independent owner designation is needed.")
    if had == {mine} and all(world_.now(one) == mine for one in its):
        raise No("desk_yours", "You lead that already.")
    with writing(state) as db:
        db.executemany("INSERT OR REPLACE INTO desk_heirs(old, new, at) VALUES(?, ?, ?)", [("\t".join(one), "\t".join(mine), now) for one in its])
    return had - {mine}


def _still_leads(state: Path, db: sqlite3.Connection, before: World, named: Address, old: Address) -> bool:
    prior = db.execute("SELECT new, at FROM desk_heirs WHERE old = ?", ("\t".join(old),)).fetchone()
    if prior and (prior[1], old, neighbours.address(prior[0])) not in before.heirs:
        return False
    with neighbours.opened(state) as peers:
        if peers is None:
            return not before.thread_versions
        if set(peers.execute("SELECT machine, number, at FROM parts WHERE name = 'threads'")) == before.thread_versions:
            return True
        current = World(before.here, time.time())
        _others(current, peers)
    current.moves = current.moved
    rows = db.execute("SELECT old, new, at FROM desk_heirs WHERE old NOT GLOB ?", (LED + "*",))
    _add(current, current.here, {"heirs": rows}, 0)
    return not current.trouble and threads.follow(current.moves, named) == old and current.now(old) == old


def take_over(state: Path, world_: World, mine: Address, old: Address, now: float) -> bool:
    named = old
    old = threads.follow(world_.moves, named)
    if (owner := world_.now(named)) == mine:
        raise No("desk_yours", "That is your own desk already.")
    former = world_.now(mine)
    if pending_handover(owner) or pending_handover(former):
        raise No("desk_conflict", "This handover is disputed. Use take-over with --keep to inspect the claims.")
    if owner != old:
        raise No("desk_heir", "That desk has already been handed over. Check who leads now before requesting another handover.")
    known = old in world_.states or any(world_.of(old))
    if old[0] == mine[0] and not known and not (known := bool(about(old)[0])):
        raise No("desk_no_such_thread", f"No thread {old[1]} is known here. Check its ID, and name its machine with --at.")
    if not known and old[0] not in world_.machines:
        raise No("desk_no_such_thread", f"No machine {old[0]} is known here. --at takes the ID of its environment, as in the address of a message.")
    with writing(state) as db:
        if not _still_leads(state, db, world_, named, old):
            raise No("desk_changed", "That desk changed during the handover. Check who leads now.")
        if former == old:
            returned = [
                (RETURNED + claim_id(source, target, at), f"{mine[1]} {key(*target)}")
                for (source, target), at in world_.claimed_at.items()
                if threads.follow(world_.moves, source) == mine
            ]
            db.execute(
                """INSERT OR IGNORE INTO desk_marks(what,seen,over,said,first,at)
                   SELECT value ->> 0, ?1, ?1, value ->> 1, ?1, ?1 FROM json_each(?2)""",
                (now, json.dumps(returned)),
            )
        db.execute(
            "INSERT OR REPLACE INTO desk_heirs(old, new, at) VALUES(?, ?, ?)",
            ("\t".join(old), "\t".join(mine), now),
        )
        db.execute("DELETE FROM desk_told WHERE thread = ? AND what LIKE 'heir:%'", (mine[1],))
    return known


def _can_decide(world_: World, mine: Address, old: Address, candidates: Collection[Address]) -> bool:
    from harness_core import who_hears

    repos = set(world_.repos.get(old, ()))
    if not repos or mine in (old, *candidates) or world_.trouble or world_.states.get(mine) not in WORKS:
        return False
    title = world_.titles.get(old, ("", 0))[0]
    if not title.casefold().startswith("captain · ") or not who_hears.subject_name(title.partition(" · ")[2]):
        return False
    if world_.now(mine) != mine or who_hears.leads(world_, old) != mine or world_.now(world_.led.get(old, NOBODY)) != mine:
        return False
    parts = {(PART, repo) for repo in repos}
    if any(not is_project(part) or world_.now(part) != mine for part in parts):
        return False
    if any(world_.now(lead) != mine for _, part, lead in world_.heirs if part in parts):
        return False
    for who in (mine, old, *candidates):
        machine = who[0]
        if (
            set(world_.repos.get(who, ())) != repos
            or who not in world_.states
            or who in world_.children
            or who in world_.moving
            or who in world_.queue_held
            or who in world_.done
            or world_.states[who] in threads.BY_HAND
            or machine in world_.unread
            or machine in world_.lost
            or machine in world_.unseen
            or world_.machines.get(machine, "unknown")
            or not 0 <= time.time() - world_.told.get(machine, ("", 0))[1] <= neighbours.SILENT_S
        ):
            return False
    return all(world_.now(who) == who for who in candidates)


def reconcile(state: Path, world_: World, mine: Address, named: Address, keep: str) -> dict[str, Address]:
    from harness_core import review_successor, who_hears

    changed = No("desk_changed", "The handover evidence changed or is incomplete. Check the claims again.")
    denied = No("desk_conflict", "The handover remains pending. Only the verified project lead can settle a captain’s handover.")
    old = threads.follow(world_.moves, named)
    case = who_hears.disputes(world_).get(old)
    if not case:
        raise No("desk_no_conflict", "There are no competing handovers of that thread here.")
    if any(world_.now(part) == (case.name, "") for _, part, _ in world_.heirs if is_project(part)):
        raise No("desk_conflict", "Project leadership is disputed. An independent owner designation is needed. Neither claimant can decide.")
    if not case.complete or not who_hears.fresh(world_) or who_hears.disputes(world_).get(old) != case:
        raise changed
    if not _can_decide(world_, mine, old, case.choices.values()):
        raise denied
    if case.name in world_.decisions and not case.chosen:
        raise changed
    if not keep:
        if case.chosen:
            raise No("desk_decided", "This handover has already been settled.")
        return case.choices
    if keep not in case.choices:
        raise changed
    if not (command := review_successor.command_origin(mine, "take-over")):
        raise denied
    if case.chosen == case.choices[keep]:
        return {keep: case.choices[keep]}
    if case.name in world_.decisions:
        raise No("desk_decided", "A different or incomplete decision is already recorded. Nothing changed.")
    with writing(state) as db:
        current = world(state, mine[0])
        if (
            not who_hears.fresh(current)
            or who_hears.disputes(current).get(old) != case
            or case.name in current.decisions
            or not _can_decide(current, mine, old, case.choices.values())
            or review_successor.command_origin(mine, "take-over") != command
        ):
            raise changed
        now = time.time()
        receipt = key(mine[1], command)
        said = f"{mine[1]} {keep} {receipt} {case.confirmation(mine, keep, receipt)}"
        db.execute("INSERT INTO desk_marks(what,seen,over,said,first,at) VALUES (?,?,?,?,?,?)", (case.name, now, now, said, now, now))
    spread(state, now)
    return {keep: case.choices[keep]}


def leads_now(db: sqlite3.Connection, world_: World, lead: Address, which: Collection[Address], now: float) -> dict[Address, list[str]]:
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
    if any(word.when >= now and threads.follow(world_.moves, word.writer) in selected for word in seen):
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
            changed = current not in seen and (writer in related or writer not in world_.states or world_.now(current.lead) in selected)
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
        old = who_hears.leads(world_, who) or (world_.now(line.lead) if line and line.lead[1] and line.route != ONCE else None)
        if old and old != lead:
            before[old].append(unit_of(world_.titles.get(who, ("", 0))[0]) or (line.unit if line else who[1]))
        rows.append((prefix + "\t".join(who), to + ("\t" + "\t".join(old) if old and old != lead else "")))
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
    db.execute("DELETE FROM desk_lines WHERE thread GLOB ? AND at < ?", (NOTICED + LED + "*", now - KEPT_S))
    notices: list[tuple[str, str, str]] = []
    batch = token_hex(8)
    for old, names in before.items():
        text = threads.one_line(f"{called} leads {len(names)} of your threads now: {', '.join(names)}", 200)
        text += ". What they say goes there. To have one back: `harness desk mine ID --yes`"
        notices.append((f"{NOTICED}{LED}{key(*old)}{batch}", "\t".join(old), text))
    db.execute(
        """INSERT OR REPLACE INTO desk_lines(thread, unit, lead, ready, text, unchecked, branch, tip, file, at)
           SELECT value ->> 0, 'WHO LEADS', value ->> 1, 0, value ->> 2, '', '', '', '', ? FROM json_each(?)""",
        (now, json.dumps(notices)),
    )
    return before


def claims(asked: str, seen: str, unchecked: str, different: str) -> list[str]:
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
    where = "".join(f" · {x}" for x in [f"{line.branch} {line.tip[:12]}".strip()] if x)
    said = "".join(f" · {one}" for one in claims(line.asked, line.seen, line.unchecked, line.different))
    file = f" · more: {line.file}" if line.file else ""
    word = "ready" if line.ready else "report"
    read = f" · {note}" if note else ""
    progress = f" · Latest report · {line.progress}" if line.progress else ""
    if line.progress_file:
        progress += f" · more: {line.progress_file}"
    return f"{word} · {line.unit}{where}{read} · {since(now - line.when)} ago · {line.text}{said}{file}{progress}"


NOTHING: Final = re.compile(r"(?:nothing|none|no)\b[\s.]*$", re.I)


def differs(line: Line) -> str:
    return "".join(
        f" · {label}: {threads.one_line(text, 140)}"
        for label, text in (("Not done", line.unchecked), ("Different", line.different))
        if text and not NOTHING.match(text)
    )


def brief(line: Line, now: float, note: str = "") -> str:
    where = "".join(f" · {x}" for x in [f"{line.branch} {line.tip[:12]}".strip()] if x)
    more = line.progress_file if line.progress else line.file
    file = f" · more: {more}" if more else ""
    word = "ready" if line.ready else "report"
    read = f" · {note}" if note else ""
    return f"{word} · {line.unit}{where}{read} · {since(now - line.notice.when)} ago · {threads.one_line(line.progress or line.text, 180)}{differs(line)}{file}"


def _all_the_same(text: str, *asks: Ask) -> str:
    from harness_core import goes_on

    return goes_on.all_the_same(text, *dict.fromkeys(ask.id for ask in asks)) if all(ask.word for ask in asks) else ""


def asked(world_: World, ask: Ask, now: float, *, answers: bool = True) -> str:
    if ask.called:
        ask = ask._replace(text=f"{ask.text} (a newer harness calls this “{ask.called}”)")
    state = world_.states.get(ask.sender, "")
    ago, way = since(now - ask.when), neighbours.send(*ask.sender, state)
    if ask.kind == RESTS:
        last = f' Its last words: "{ask.text}"' if ask.text else ""
        return (
            f"{ask.unit} RESTS since {ago}, nothing will wake it, and it hasn't answered its last order, from {clock(ask.at)}.{last} If it is to go on: {way}"
        )
    if ask.kind == WENT:
        return ask.text if ask.meanwhile == RESULT else f"{ask.unit} {ask.text}. There is nothing to do."
    if ask.kind == LIMIT and ask.meanwhile == AGAIN:
        return f"{ask.unit} IS STUCK since {clock(ask.at)}: {ask.text}, and there is room again by now. A message wakes it: {way}"
    if ask.kind == LIMIT and (said_ := _unanswered(world_, ask)):
        return f"{ask.unit} IS STUCK since {clock(ask.at)}: {said_}."
    if ask.kind == LIMIT and ask.meanwhile == ITSELF:
        return f"{ask.unit} IS STUCK since {clock(ask.at)}: {ask.text}. A message only fails too.{_all_the_same(ask.text, ask)}"
    if ask.kind == LIMIT:
        return f"{ask.unit} IS STUCK since {clock(ask.at)}: {ask.text}. A message only fails too, until there is room or another account takes over.{_all_the_same(ask.text, ask)}"
    if ask.kind == STOPPED:
        return f"{ask.unit} IS STUCK, {ago} ago: {ask.text}. A message wakes it: {way}"
    from harness_core import who_hears

    until = f" · until then: {ask.meanwhile}" if ask.meanwhile else ""
    until += f" · {why}" if (why := who_hears.instead(world_, ask)) else ""
    way = f' -> `harness desk answer {answer_reference(ask)} "..."`' if answers else ""
    return f"{ask.unit} {KINDS[ask.kind]}, {since(now - ask.when)} ago: {ask.text}{until}{way}"


GOES: Final = "goes:"


def goes(thread: str) -> str:
    return f"{GOES}{key(thread, GOES)[:16]}"


def word(world_: World, ask: Ask, stood: float = 0) -> tuple[str, float]:
    said_ = max((world_.mark(name) for name in (goes(ask.sender[1]), f"{GOES}{ask.id}")), key=lambda mark: mark.over)
    return (said_.said, said_.over) if said_.over > (stood or ask.at) else ("", 0.0)


def go_on(state: Path, world_: World, lead: Address, ids: Collection[str], instance: str, now: float) -> tuple[list[Ask], list[str]]:
    found = [open_ask(world_, lead, id_) for id_ in dict.fromkeys(ids)]
    if other := [ask.id for ask in found if ask.kind != LIMIT]:
        raise No("desk_not_stopped", f"{', '.join(other)}: no thread whose account is empty. `harness desk` shows which are.")
    from harness_core.goes_on import older

    can = [ask for ask in found if ask.word]
    not_ = [f"{ask.unit}: {_A_PERSON if ask.word is False else older(ask.sender)}." for ask in found if not ask.word]
    if not can:
        raise No("desk_nobody_can", " ".join(not_))
    _set(state, [(name, now, now, instance, now) for ask in can for name in (goes(ask.sender[1]), f"{GOES}{ask.id}")])
    return can, not_


_A_PERSON: Final = (
    "the harness doesn't let it go on, because a person has begun or stopped it, it waits for one, or it is a reader for whom the harness begins another one"
)


GATHER_S: Final = 120
GATHERED_S: Final = 300


def gathers(asks: Collection[Ask], now: float, due: Callable[[Ask], float]) -> float:
    stuck = [ask for ask in asks if ask.kind == LIMIT and ask.when <= now]
    first = min((due(ask) for ask in stuck), default=now + 1)
    return min(max(ask.when for ask in stuck) + GATHER_S, first + GATHERED_S) if first <= now else 0


def gathered(asks: Collection[Ask], now: float, due: Callable[[Ask], float]) -> list[Ask]:
    until = gathers(asks, now, due)
    return [ask for ask in asks if (0 < until <= now and ask.when <= now if ask.kind == LIMIT else due(ask) <= now)]


def together(world_: World, asks: Sequence[Ask], now: float) -> dict[str, str]:
    groups: defaultdict[tuple[str, str], list[Ask]] = defaultdict(list)
    lines: dict[str, list[str]] = {ask.id: [] for ask in asks}
    for ask in asks:
        if ask.kind == LIMIT and ask.meanwhile != AGAIN:
            groups[LIMIT, ask.text.partition(" has no room left")[0]].append(ask)
        elif ask.kind == WENT and ask.meanwhile != RESULT:
            groups[WENT, ""].append(ask)
        else:
            lines[ask.id].append(asked(world_, ask, now))
    for (kind, whose), its in groups.items():
        one = {ask.sender for ask in its}
        if len(one) < 2:
            for ask in its:
                lines[ask.id].append(asked(world_, ask, now))
            continue
        if kind == WENT:
            text = "; ".join(dict.fromkeys(f"{ask.unit} {ask.text}" for ask in its))
            group = f"{len(one)} threads have gone on, and there is nothing to do: {text}."
        else:
            group = _stuck(world_, whose, its)
        for id_ in {ask.id for ask in its}:
            lines[id_].append(group)
    return {id_: "\n".join(dict.fromkeys(entries)) for id_, entries in lines.items()}


def _unanswered(world_: World, ask: Ask) -> str:
    from harness_core.goes_on import NAMES, SAID

    said_, _ = word(world_, ask)
    name = NAMES.get(said_, said_)
    return f"you have said {name}, and its machine does that at its next look" if said_ and f"{SAID}{name}," not in ask.text else ""


def _stuck(world_: World, whose: str, asks: Sequence[Ask]) -> str:
    whys: dict[str, list[Ask]] = {}
    until = ""
    for ask in {ask.id: ask for ask in asks}.values():
        why, dot, end = ask.text.partition(" has no room left")[2].partition(". It goes on by itself")
        why = why.removeprefix(", and ")
        until = until or f". They go on by themselves{end}"[: 400 * bool(dot)]
        if said_ := _unanswered(world_, ask):
            whys.setdefault(said_, []).append(ask)
        else:
            whys.setdefault(why or "they go on or wait by themselves", []).append(ask)

    def units(its: Sequence[Ask]) -> str:
        return ", ".join(dict.fromkeys(ask.unit for ask in its))

    many = len({ask.sender for ask in asks})
    out = [f"{many} THREADS ARE STUCK since {clock(min(ask.at for ask in asks))}: {whose} has no room left{until}. A message to one only fails too."]
    out += [f"- {units(its)}: {why}.{_all_the_same(why, *its)}" for why, its in whys.items()]
    return "\n".join(out)


def named(ask: Ask, now: float) -> str:
    return f"{ask.unit} {({**KINDS, **OUTSIDE})[ask.kind]}, {since(now - ask.when)} ago"


def message(world_: World, to: Address, text: str) -> str:
    if why := held(world_, to):
        return f"nothing now, because it {why}"
    there = f'environmentId="{to[0]}", ' if to[0] != world_.here else ""
    return f'`t3_thread_send({there}threadId="{to[1]}", mode="auto", message={json.dumps(text, ensure_ascii=False)})`'


def answer_comes(world_: World, ask: Ask, text: str) -> str:
    from harness_core import who_hears

    to = world_.now(ask.sender)
    if why := held(world_, to):
        return f"{ask.unit} {why}"
    if state_of(world_, to) in WORKS:
        return f"{ask.unit} reads it at their next step."
    if who_hears.reach(world_, to, returning=True).how == who_hears.WAKE:
        return f"{ask.unit} rests and gets it as a message now. Send nothing."
    call = message(world_, to, f'To "{ask.text}": {text}')
    return f"{ask.unit} rests. This brings it to them: {call}"


def lead_of(state: Path, world_: World, mine: Address) -> tuple[str, Address | None]:
    from harness_core import who_hears

    title, lead = about(mine)
    last = None if world_.past else last_lead(state, mine[1])
    return title, who_hears.default_lead(world_, mine, last, lead)


def _above(state: Path, world_: World, thread: str) -> set[Address] | None:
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
    from harness_core import own_changes, parity

    with suppress(HarnessError, OSError):
        repos = [repo for repo, _ in own_changes.around(root)]
        return {*parity.apart(repos, own_changes.identity)[0].values()} - {""}
    return set()


def _warnings(found: World, thread: str) -> list[Ask]:
    from harness_core import who_hears

    mine = found.here, thread
    return [
        ask
        for ask in found.asks
        if ask.kind == DONT
        and found.open(ask)
        and not (who_hears.leads(found, found.now(ask.sender)) == mine and who_hears.captain_hold(found, ask.sender, ask.lead))
    ]


def donts(state: Path, thread: str, root: Path | None = None) -> list[str]:
    if not (here := threads.machine()):
        return []
    now = time.time()
    try:
        found = world(state, here)
    except _broken() as exc:
        return [f"Whether somebody has said a don't can't be read right now ({type(exc).__name__}): see `harness desk`."]
    said = _warnings(found, thread)
    if said:
        desks, repos = _above(state, found, thread), works_in(root or Path.cwd())
        said = [
            ask
            for ask in said
            if desks is None
            or desks & {found.now(ask.lead), found.hears(ask).whom}
            or any(repos & {*found.repos.get(found.now(who), ())} for who in (ask.sender, ask.lead))
        ]
    told = [f"{ask.unit} says since {since(now - ask.when)}: {ask.text} (`harness desk`, {ask.id})" for ask in said]
    return told + ([found.trouble] if found.trouble else [])


HEAD: Final = "On your desk, from agents and not from your user:"
_ALL: Final = "`harness desk` has all of it."


def _fits(texts: Collection[tuple[str, str]], room: int) -> tuple[list[str], set[str]]:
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


def _cut(text: str, room: int) -> str:
    if len(text) < room or room < _ENOUGH:
        return text
    kept = text[: room - len(_REST) - 2]
    return f"{kept.rpartition(chr(10))[0] or kept}\n{_REST}"


def _grace(ask: Ask) -> float:
    return GRACE_S if ask.kind in KINDS else 0 if ask.kind in (WENT, RESTS) else STOOD_S


def came(thread: str, wanted: Mapping[str, float]) -> set[str]:
    if not wanted:
        return set()
    begin = datetime.fromtimestamp(min(wanted.values()) - NEAR_S, UTC).isoformat()[:19]
    try:
        with _t3() as db:
            rows = db.execute(_CAME, (thread, begin)).fetchall()
    except HarnessError:
        return set()
    return {name for at, text in rows for name, when in wanted.items() if name in str(text or "") and _seconds(at) >= when - NEAR_S}


def _notes(state: Path, found: World, lines: Collection[Line], now: float) -> dict[str, str]:
    if not any(line.ready and line.tip for line in lines):
        return {}
    from harness_core import readings

    return readings.on_desk(state, found, lines, now)


def _again(state: Path, found: World, lead: Address, asks: Collection[Ask], now: float) -> dict[str, str]:
    if not asks:
        return {}
    with migration_view.opened(store(state)) as db:
        ask = "SELECT max(at) FROM desk_told WHERE thread = ? AND what = 'open'"
        last = db.execute(ask, (lead[1],)).fetchone()[0] if db else None
    read = [found.mark(name).first for x in asks for name in (x.id, read_by(x, lead))]
    if now - max(last or 0, *read) < STILL_S:
        return {}
    return {x.id: f"Still open: {named(x, now)}: {threads.one_line(x.text, 100)}" for x in asks}


def _blind(state: Path, found: World, lead: Address, now: float, room: int, done: _Shown) -> list[str]:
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
    from harness_core import landing, who_hears

    if not who_hears.may_lead(found, lead):
        return []
    lines, asks = found.of(lead)
    asks = [ask for ask in asks if ask.kind != WENT or ask.meanwhile == RESULT]
    was = {line.key: line for line in lines}
    moved = landing.later(state, found, lines)
    lines = [x for x in moved if x == was[x.key] or x.when <= now]
    own = {
        f"differs:{key(x.key, said)}": f"handed in · {x.unit}{said}"
        for x in moved
        if x not in lines and (said := differs(x)) and not found.read(was[x.key], lead)
    }
    own = {name: text for name, text in own.items() if not found.mark(name).seen}
    unread = [ask for ask in asks if not found.read(ask, lead)]
    fresh = [line for line in (x.notice for x in lines) if not found.read(line, lead)]
    sent = {x.id: x.when for x in unread if x.kind in KINDS}
    named = came(lead[1], sent | {x.short: x.when for x in fresh})
    known = [ask for ask in unread if ask.id in named]
    told = [line for line in fresh if line.short in named]
    done.read(lead, told, known, now)
    late = gathered([ask for ask in unread if ask not in known], now, lambda ask: ask.when + _grace(ask))
    fresh = [line for line in fresh if line not in told]
    if fresh and not begins:
        with migration_view.opened(store(state)) as db:
            ask = "SELECT max(at) FROM desk_told WHERE thread = ? AND what = 'quiet'"
            last = db.execute(ask, (lead[1],)).fetchone()[0] if db else None
        if last and 0 <= now - last < QUIET_S:
            fresh = [line for line in fresh if line.ready]
    fresh.sort(key=lambda line: (not line.ready, -line.when))
    again = _again(state, found, lead, [x for x in asks if x not in unread and x.kind != RESTS], now) if begins else {}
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
    out += who_joins(state, found, lead, first, now, space - sum(len(t) + 1 for t in out))
    return [HEAD, *out, said_once.once(_ALL)]


def who_joins(state: Path, world: World, lead: Address, lines: Collection[Line], now: float, room: float = math.inf) -> list[str]:
    hint = "This project doesn't land by itself. Whoever leads it joins it after the checks on a clean export, and only the active lead pushes."
    repos = list[Collection[str]]()
    for x in lines:
        if x.ready:
            if repo := repo_of(world, x):
                repos.append((repo,))
            else:
                who = threads.follow(world.moves, x.sender)
                known = world.repos.get(who) or world.origins.get(who, ("", ()))[1]
                repos.append(known or world.repos.get(world.now(x.lead)) or world.repos.get(lead, ()))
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


def tell(state: Path, thread: str, what: Collection[str], now: float, over: str = "") -> None:
    with writing(state) as db:
        told(db, thread, what, now, over)


def told(db: sqlite3.Connection, thread: str, what: Collection[str], now: float, over: str, marks: Collection[str] = ()) -> None:
    db.execute("DELETE FROM desk_told WHERE thread = ? AND what = ?", (thread, over))
    _tell(db, [(thread, one) for one in what], now)
    if marks:
        _put(db, [(name, now, 0.0, "", now) for name in marks])


def _tell(db: sqlite3.Connection, told: Collection[tuple[str, str]], now: float) -> None:
    db.execute(
        "INSERT OR REPLACE INTO desk_told(thread, what, at) SELECT value ->> 0, value ->> 1, ? FROM json_each(?)",
        (now, json.dumps(list(told))),
    )
    db.execute("DELETE FROM desk_told WHERE at < ?", (now - PAST_S - KEPT_S,))


ANSWERED: Final = "answered:"


def unread_answers(state: Path, world_: World, mine: Address) -> list[tuple[str, str]]:
    from harness_core import who_hears

    _, asks = world_.said_by(mine)
    if not asks:
        return []
    with migration_view.opened(store(state)) as db:
        ask = "SELECT what, at FROM desk_told WHERE thread = ?"
        told: dict[str, float] = dict(db.execute(ask, (mine[1],))) if db else {}
    now = time.time()
    if now - told.get("tried:woke", 0) < who_hears.AGAIN_S:
        return []
    texts: dict[str, tuple[str, float]] = {}
    for one in asks:
        mark = world_.mark(one.id)
        wrote = world_.heard.get((mine[1], world_.now(one.lead)), 0) > one.when
        if mark.over >= one.at:
            said = f'Your lead has answered "{one.text}": {mark.said or "settled"}'
            texts[ANSWERED + one.id] = said, one.when
        elif wrote and world_.open(one):
            said = f'Your lead has written to you since you said "{one.text}". If that settles it: `harness desk close {one.id}`.'
            texts[f"wrote:{one.id}"] = said, one.when
    new = {x: texts[x] for x in texts if x not in told and f"woke:{x}" not in told}
    if had := came(mine[1], dict(new.values())):
        keys = [key for key, (said, _) in new.items() if said in had]
        who_hears.claimed(state, mine[1], "woke", keys, now)
    return [(key, said) for key, (said, _) in new.items() if said not in had]


def brings(unit: str, ready: bool, text: str, short: str, details: Collection[str] = ()) -> str:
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
    said = [GONE[why] for _, why in passed if why in GONE]
    return f"Your lead {said[0]}" if said else "You lead in the place of your own lead"


def last_lead(state: Path, thread: str) -> Address | None:
    with migration_view.opened(store(state)) as db:
        ask = "SELECT lead FROM desk_past WHERE thread = ? AND kind IN ('ready', 'report') AND at > ? ORDER BY at DESC LIMIT 1"
        row = db.execute(ask, (thread, time.time() - 3 * KEPT_S)).fetchone() if db else None
    return neighbours.address(row[0]) if row else None


def took_over(state: Path, since: Mapping[str, float]) -> set[str]:
    here = threads.machine()
    with (
        suppress(sqlite3.Error, HarnessError),
        migration_view.opened(store(state), 0.1) as db,
    ):
        rows = db.execute("SELECT new, MAX(at) FROM desk_heirs WHERE at >= ? GROUP BY new", (min(since.values(), default=0),)) if db else ()
        last: dict[str, float] = {}
        for new, at in rows:
            name = "\t".join(str(new).removeprefix(LED).split("\t", 2)[:2])
            last[name] = max(last.get(name, 0), at)
        return {one for one, then in since.items() if last.get(f"{here}\t{one}", -1) >= then}
    return set()


def heir_of(mine: Address, heir: Address) -> str:
    if pending_handover(heir):
        return "This handover is disputed. Neither claim has been confirmed."
    other = f" --at {heir[0]}" if heir[0] != mine[0] else ""
    return f"Thread {heir[1]} leads in your place now. To lead again yourself: `harness desk take-over {heir[1]}{other}`."


def _led(state: Path, mine: Address, heir: Address, room: int, done: _Shown) -> str:
    said, name = heir_of(mine, heir), f"heir:{heir[1]}"
    with migration_view.opened(store(state)) as db:
        ask = "SELECT 1 FROM desk_told WHERE thread = ? AND what = ?"
        if len(said) >= room or (db and db.execute(ask, (mine[1], name)).fetchone()):
            return ""
    done.tell(mine[1], [name])
    return said


def between(state: Path, thread: str, now: float, begins: bool, room: int) -> str:
    if not (here := threads.machine()):
        return ""
    found, mine, done = glimpse(state, here), (here, thread), _Shown()
    if (heir := found.now(mine)) != mine:
        out = [_led(state, mine, heir, room, done)]
    else:
        out = _for_lead(state, found, mine, now, begins, room, done)
        left = room - sum(len(text) + 1 for text in out)
        mine_, names = _fits(unread_answers(state, found, mine), left)
        done.tell(thread, names)
        out += mine_
        if begins:
            left = room - sum(len(text) + 1 for text in out)
            out += _blind(state, found, mine, now, left, done)
    done.write(state, now, HOOK_S, text := "\n".join(out))
    return text


def _one_step(repo: Path) -> set[str] | None:
    from harness_core import migration_map, own_changes

    policy = migration_map.settings_of(repo)
    if policy["live"] or policy["qa"]:
        return None
    warned: list[str] = []
    raw = own_changes.ask(
        repo,
        "for-each-ref",
        "--include-root-refs",
        "--format=%(refname)%00%(symref)%00%(objecttype)%00%(objectname)%00%(parent)",
        "HEAD",
        "refs/remotes/*/main",
        "refs/remotes/*/master",
        "refs/remotes/origin/qa",
        "refs/heads/main",
        "refs/heads/master",
        warned=warned,
    )
    if warned:
        return None
    refs = dict(line.split("\0", 1) for line in raw.splitlines())
    remote = [name for name in refs if name.startswith("refs/remotes/")]
    if remote != ["refs/remotes/origin/main"] or "HEAD" not in refs:
        return None
    ref, kind, head, parent = refs["HEAD"].split("\0")
    other, target, main, *_ = refs[remote[0]].split("\0")
    if not ref.startswith("refs/heads/") or other or kind != "commit" or target != "commit" or " " in parent:
        return None
    if head == main:
        return set()
    if parent != main:
        return None
    log = own_changes.ask(repo, "log", "--no-show-signature", "--no-walk", "--format=%H%x00%an%x00%at%x00%s", "HEAD", "--")
    if len(log.splitlines()) != 1:
        return None
    oid, author, when, subject = log.removesuffix("\n").split("\0")
    return {own_changes.key_of(author, when, subject)} if oid == head else None


def _unpublished(repo: Path) -> set[str]:
    from harness_core import own_changes

    with suppress(HarnessError, OSError, ValueError):
        if (keys := _one_step(repo)) is not None:
            return keys
    told = own_changes.published(repo, own_changes.lines_of(repo), ())[0]
    return {one.key for one in own_changes.commits(repo, ["HEAD"], told).values()}


def _branch_owners(found: World, asks: list[Ask]) -> dict[Ask, frozenset[Address]]:
    from harness_core import leading

    units = {x.unit: set[Address]() for x in asks if x.unit.casefold() not in ROLES}
    if units:
        for who, (title, _) in found.titles.items():
            if (unit := unit_of(title)) in units and not leading.reads(who, title):
                units[unit].add(who)

    @cache
    def members(unit: str, near: frozenset[str]) -> frozenset[Address]:
        return frozenset(who for who in units[unit] if not near.isdisjoint(found.repos.get(who, ())))

    @cache
    def owners(unit: str, sender: Address, lead: Address) -> frozenset[Address]:
        if unit.casefold() in ROLES:
            return frozenset((sender,))
        near = frozenset(found.repos.get(sender, ())).union(found.repos.get(lead, ()))
        group = members(unit, near)
        return group if group or sender in units[unit] else frozenset((lead,))

    return {x: owners(x.unit, found.now(x.sender), found.now(x.lead)) for x in asks}


def _open_branch_warnings(db: sqlite3.Connection, found: World, thread: str, asks: list[Ask]) -> list[Ask]:
    query = """SELECT j.value, a.thread, a.at, a.unit FROM json_each(?) j
               LEFT JOIN desk_asks a ON a.id = j.value AND a.kind = ? AND a.over = 0
               LEFT JOIN desk_told t ON t.thread = ? AND t.what = 'dont:' || j.value
               WHERE t.what IS NULL"""
    active = {i: (who, at, unit) for i, who, at, unit in db.execute(query, (json.dumps([x.id for x in asks]), DONT, thread))}
    receipts = {objection(x.sender, x.id, x.at) for x in asks}
    questions = {name.rpartition(":")[0] for name in receipts}
    current = World(found.here, marks={q: found.marks[q] for q in questions if q in found.marks})
    keys = receipts | set(active)
    marks = """SELECT what, seen, over FROM json_each(?) j CROSS JOIN desk_marks m ON m.what = j.value"""
    evidence = {name: (seen, over, "", 0.0) for name, seen, over in db.execute(marks, (json.dumps(list(keys)),))}
    staged = {prefix + q for q in questions for prefix in ("!local:", "!peer:")}
    saved = """SELECT name, at, said FROM json_each(?) j CROSS JOIN kept k ON k.name = j.value"""
    for name, at, value in db.execute(saved, (json.dumps(list(receipts | staged)),)):
        if name in staged:
            current.marks[name] = Mark(at, 0, value, 0)
        elif value == "1":
            evidence.setdefault(name, (at, at, "", at))
    _add(current, found.here, {"marks": evidence}, 0)
    return [x for x in asks if x.id in active and (x.sender[0] != found.here or active[x.id] == (x.sender[1], x.at, x.unit)) and not _resolved(current, x)]


def builds_on(state: Path, thread: str, now: float, begins: bool, room: int) -> str:
    found = glimpse(state, threads.machine())
    with migration_view.opened(store(state), HOOK_S) as db:
        told = {row[0] for row in db.execute("SELECT what FROM desk_told WHERE thread = ?", (thread,))} if db else set[str]()
    asks = [x for x in _warnings(found, thread) if f"dont:{x.id}" not in told and (found.here, thread) not in (x.sender, found.now(x.lead))]
    if not asks:
        return ""
    from harness_core import neighbours_list

    whose = _branch_owners(found, asks)
    scopes = {group: neighbours_list.digest(sorted(group)) for group in set(whose.values())}
    proofs = {x: f"branch:{x.id}:" + neighbours_list.digest((x.sender, x.at, x.unit, x.lead, scopes[group])) for x, group in whose.items() if group}
    ids = {x.id for x in asks}
    previous = {name for name in told if name.startswith("branch:") and name.split(":", 2)[1] in ids}
    asks = [x for x in proofs if begins or proofs[x] not in previous]
    keep = set[str]() if begins else previous.intersection(proofs.values())
    if not asks and keep == previous:
        return ""

    confirmed: set[str] = set()
    try:
        if not asks:
            return ""
        hits, misses = _branch_matches(state, found, thread, {x: whose[x] for x in asks}, proofs, previous - keep if not begins else set())
        asks = [x for x in asks if whose[x] in hits or whose[x] in misses]
        if not asks:
            return ""
        with migration_view.opened(store(state), HOOK_S) as local:
            if local is None:
                if told or store(state).is_file():
                    return ""
            else:
                with local:
                    local.execute("BEGIN")
                    asks = _open_branch_warnings(local, found, thread, asks)
        confirmed = {name for x in asks if whose[x] in misses for name in (proofs[x] + misses[whose[x]], f"looked:{x.id}")}
    finally:
        expired, new = previous - keep - confirmed, confirmed - told
        if expired or new:
            with writing(state, HOOK_S) as db:
                if expired:
                    db.execute("DELETE FROM desk_told WHERE thread = ? AND what IN (SELECT value FROM json_each(?))", (thread, json.dumps(list(expired))))
                if new:
                    _tell(db, [(thread, name) for name in new], now)

    said, names = _fits(
        [
            (
                f"dont:{x.id}",
                f'Your branch has commits of {x.unit}, and since {since(now - x.when)} somebody says: "{x.text}" Ask your lead how to go on (`harness desk`, {x.id}).',
            )
            for x in asks
            if whose[x] in hits
        ],
        room,
    )
    text = "\n".join(said)
    done = _Shown()
    done.tell(thread, names)
    done.write(state, now, HOOK_S, text)
    return text


def _branch_matches(
    state: Path,
    found: World,
    thread: str,
    whose: dict[Ask, frozenset[Address]],
    proofs: dict[Ask, str],
    previous: set[str],
) -> tuple[set[frozenset[Address]], dict[frozenset[Address], str]]:
    from harness_core import neighbours_list, own_changes, parity, radar

    with neighbours.opened(state, HOOK_S) as db:
        if db is None:
            return set(), {}
        version = db.execute("PRAGMA data_version").fetchone()
        folder = neighbours_list.notice_folder(db, found.here, thread)
        if not folder or not Path(folder).is_dir():
            return set(), {}
        groups = set(whose.values())
        wanted = {who for group in groups for who in group}
        complete = False
        rivals: set[Address] = set()
        stamp = ""

        def on_branch(candidates: set[str], competition: neighbours_list.Competition) -> set[str]:
            nonlocal complete, rivals, stamp
            if previous:
                missing = {group for group in groups if group.isdisjoint(covered)}
                contested = {name.rpartition(":")[0] for name in previous}
                due = {proofs[x] for x, group in whose.items() if group not in missing}
                if due and due <= contested:
                    rivals, stamp = competition(candidates)
                    if stamp and all(f"{proof}:{stamp}" in previous for proof in due):
                        complete = True
                        return set()
            matches: set[str] = set()

            def check(repo: Path) -> None:
                if len(matches) < len(candidates):
                    matches.update(_unpublished(repo) & candidates)

            with radar.one_look():
                inside, closed = parity.apart([Path(folder)], own_changes.around)
                repos = inside.get(Path(folder), [])
                _, unread = parity.apart((repo for repo, _ in repos), check)
            complete = bool(repos) and not (closed or unread)
            rivals, stamp = competition(matches)
            return matches

        covered: set[Address] = set()
        first = neighbours_list.first_authors(db, wanted, found.moves, on_branch, covered=covered, version=version[0])
        if first is None or version != db.execute("PRAGMA data_version").fetchone():
            return set(), {}
    made = set(first.values())
    hits = {group for group in groups if not group.isdisjoint(made)}
    misses = {group: "" if group.isdisjoint(rivals) else ":" + stamp for group in groups - hits if complete and group <= covered}
    return hits, misses
