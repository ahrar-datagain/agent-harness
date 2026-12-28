"""What somebody has handed out, and that its end comes back to them by itself.

A command that goes on elsewhere used to end in a file there, and whoever had started it went and looked: about 575 times in
33 hours, and two times in three there was nothing yet. So each handing out is a line at the machine of whoever did it, and it
stays open until its end has been read.

The end is said by the work itself. A command is a service of the user's systemd, which runs one last line after it, however
it ended. That line writes a file first and only then tells anybody, so an end is also known where nobody could be told. No
process waits meanwhile, and T3 is not asked. The exchange of `neighbours` brings it to the other machine.

Whoever works reads it between two steps. Whoever rests is woken once. Nothing here starts any other work, and what could
not be told stays open and is tried again."""

import json
import math
import os
import pwd
import re
import shlex
import signal
import sqlite3
import subprocess
import sys
import time
import zlib
from collections import defaultdict
from collections.abc import Callable, Collection, Generator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from hashlib import sha256
from importlib import import_module
from pathlib import Path
from secrets import token_hex
from typing import TYPE_CHECKING, Any, Final, NamedTuple, cast

from harness_core import (
    desk,
    files,
    limits_read,
    migration_view,
    neighbours,
    paths,
    said_once,
    threads,
    who_hears,
)
from harness_core.errors import HarnessError
from harness_core.neighbours import Row, since
from harness_core.threads import Address

if TYPE_CHECKING:
    from harness_core import handed_turns

ID: Final = re.compile(r"[0-9a-f]{12}")
COMMAND: Final = "command"
KINDS: Final = (COMMAND,)
FINISHED, FAILED, STOPPED, GONE = "finished", "failed", "stopped", "gone"
LEFT: Final = "left"
TIME, MEMORY = "time_over", "memory"
HOW: Final = {
    FINISHED: "finished",
    LEFT: "has ended, and what it had left running was ENDED with it",
    FAILED: "FAILED",
    TIME: "was ENDED by its time limit",
    MEMORY: "was ENDED because its memory ran out",
    STOPPED: "was stopped",
    GONE: "is GONE, and nobody knows how it ended",
}
KEPT_S: Final = 14 * 86_400
PRINTED_S: Final = 2 * 86_400
"""So long it can be read what a command has printed. That is a folder with six files for each, and one thread can hand out 1,300
in a day."""
MOST: Final = 300
SHOWN: Final = 6
"""So many ends at one step. The others come at the next one."""
LIMIT_S: Final = 2 * 3600
"""How long a command may take if nobody says it. Nothing is left running without an end."""
FRESH_S: Final = 60
"""So long a service may take to begin before anybody asks where it is."""
SILENT_S: Final = 15 * 60
"""After so long without a word from a machine, nobody knows how things stand there. Two that meet do so every ten minutes."""
LOST_S: Final = 30 * 60
"""After so long whoever has something out on a machine hears that it can't be reached."""
AGAIN_S: Final = 605
"""So often whoever has something out asks for it, if nobody works at that machine. The exchange meets a machine that has
nothing new after 600."""
TOGETHER_S: Final = 120
"""Whoever was woken is left alone for so long. What ends meanwhile comes with the next one."""
OLD_S: Final = 86_400
"""Nobody is woken for what is older. It is shown all the same."""
STOP_S: Final = 30
GIVES_WAY: Final = "app-handed.slice"
WEIGHTS: Final = ("CPUWeight=5", "IOWeight=5")
"""T3's slice has a CPU weight of 10. Five jobs with 5 each would get more than twice that, so they share one slice.
IOWeight needs the io controller delegated to the user's manager and weights enabled on the disk. See docs/disk.md."""
ANSWER_S: Final = 60
TAIL: Final = 8192
HIDDEN: Final = "looks like a password, so it stays there"

_DDL: Final = """
CREATE TABLE IF NOT EXISTS handed_out(
  id TEXT PRIMARY KEY, thread TEXT NOT NULL, kind TEXT NOT NULL, name TEXT NOT NULL, place TEXT NOT NULL,
  begun REAL NOT NULL, longest REAL NOT NULL, by REAL NOT NULL DEFAULT 0, sure REAL NOT NULL DEFAULT 0, over REAL NOT NULL DEFAULT 0,
  folder TEXT NOT NULL DEFAULT '', target TEXT
) STRICT, WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS handed_jobs(
  id TEXT PRIMARY KEY, giver TEXT NOT NULL, kind TEXT NOT NULL, name TEXT NOT NULL, boot TEXT NOT NULL,
  promised TEXT NOT NULL, begun REAL NOT NULL, ended REAL NOT NULL DEFAULT 0, how TEXT NOT NULL DEFAULT '', code INTEGER,
  said TEXT NOT NULL DEFAULT '', result TEXT NOT NULL DEFAULT '', waited REAL NOT NULL DEFAULT 0
) STRICT, WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS handed_home(
  id TEXT PRIMARY KEY, machine TEXT NOT NULL, shift REAL NOT NULL, at REAL NOT NULL, said TEXT NOT NULL
) STRICT, WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS handed_turns(
  thread TEXT PRIMARY KEY, began REAL NOT NULL, ended REAL NOT NULL, how TEXT NOT NULL, behind INTEGER NOT NULL,
  said TEXT NOT NULL, wrote REAL NOT NULL DEFAULT 0
) STRICT, WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS handed_ends(
  thread TEXT NOT NULL, run TEXT NOT NULL, began REAL NOT NULL, ended REAL NOT NULL,
  how TEXT NOT NULL, behind INTEGER NOT NULL, said TEXT NOT NULL,
  PRIMARY KEY(thread, run, began, ended, how, behind, said)
) STRICT, WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS handed_ends_time ON handed_ends(ended);
CREATE TABLE IF NOT EXISTS handed_unreached(
  place TEXT PRIMARY KEY, at REAL NOT NULL, why TEXT NOT NULL
) STRICT, WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS handed_clock(one INTEGER PRIMARY KEY, due REAL NOT NULL) STRICT, WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS handed_read(
  id TEXT NOT NULL, thread TEXT NOT NULL, at REAL NOT NULL, PRIMARY KEY(id, thread)
) STRICT, WITHOUT ROWID;
"""
"""`handed_out` is at the machine of whoever handed it out. `sure` is when the other one has said that it runs, and `by` after
how many seconds it should be through. For named work, `folder` is the local timing project and `target` the execution
directory. An empty remote target means its default home. A null target means the destination was not recorded.
`handed_jobs` is at the one where it runs. `handed_home` has what that one said when it was asked directly, and
`handed_read` which ends which thread has read, and under no thread what this machine has noted for itself. `handed_turns` has what each thread of this machine has said of
its last turn (`handed_turns.py`), and when whoever began it wrote to it last. `handed_ends` keeps the filtered hooks
between two looks, including ambiguous ones. `handed_unreached` has the machines that did
not answer when they were asked directly, and `handed_clock` when somebody comes back by itself."""
EVENTS: Final = ("Stop", "StopFailure")
"""A turn has ended. Claude calls the second one instead of the first if it ended with an error."""
OTHER_EVENTS: Final = ("Stop",)
"""Codex and Antigravity."""
BEGAN: Final = "began"
"""Since when this machine tells of threads. What had ended before is old news, and all of it would come at once."""
OUTCOMES: Final = "outcomes"
"""The first look with individual run evidence. Older installations already have BEGAN."""
TIDIED: Final = "tidied"
"""When this machine last let go of what is old."""


class No(HarnessError):
    """A refusal with a sentence for whoever ran the command."""

    def __init__(self, code: str, said: str) -> None:
        super().__init__(code)
        self.said = said


class Unknown(No):
    """Nobody knows whether it happened."""


class Job(NamedTuple):
    """Work as the machine tells it where it runs. `begun` and `ended` are by its clock, and `when` is its end by ours."""

    id: str
    machine: str
    giver: Address
    kind: str
    name: str
    begun: float
    ended: float
    how: str
    code: int | None
    said: str
    result: str
    # For so many seconds it has waited for room so far, and since when it does so now, by its clock. 0 if it does not.
    waited: float
    waits: float
    why: str
    when: float


class Turn(NamedTuple):
    """One turn. The original request and message clocks survive relays. Display times are by our clock."""

    who: Address
    unit: str
    wrote: float
    ended: float
    how: str
    said: str
    title: str
    # When that was written by the clock of its machine. By ours it is a little different after each exchange.
    message: float
    run: str = ""
    requested: float = 0
    launch: Address | None = None
    began: float = 0
    history: bool = False
    held: str = ""

    @property
    def complete(self) -> bool:
        # The projection can time the message and its answer to the very same instant.
        return self.ended > self.wrote or bool(
            self.run and self.ended and self.ended == self.wrote
        )

    @property
    def id(self) -> str:
        """A run stays the same through a later hook, observation, move or change of lead."""
        if self.launch or self.run:
            return desk.key("\t".join(self.who), f"{self.run}\n{self.requested!r}")[:12]
        return self.legacy(self.message)

    def legacy(self, message: float) -> str:
        """Older senders could report an end before the first message sample, with a zero clock."""
        return sha256(f"{self.who[1]}\n{message!r}".encode()).hexdigest()[:12]

    def legacy_keys(self) -> set[str]:
        """A restored run may have been reported individually or as part of a count."""
        if not self.run:
            return set()
        ids = {self.legacy(at) for at in {self.message, 0.0}}
        return ids | {"notice:" + key for key in ids}


class Out(NamedTuple):
    """What a thread of this machine has handed out."""

    id: str
    thread: str
    kind: str
    name: str
    place: str
    begun: float
    longest: float
    by: float
    sure: float
    over: float
    folder: str


@dataclass
class World:
    """What was handed out, and how it stands. Who hears of it now is up to `who_hears`, by what `board` knows."""

    board: desk.World
    jobs: dict[str, Job] = field(default_factory=dict[str, Job])
    out: dict[str, Out] = field(default_factory=dict[str, Out])
    turns: list[Turn] = field(default_factory=list[Turn])
    # Who has read what, or was told it by the thread itself, at the address that they had then.
    read: dict[str, set[Address]] = field(
        default_factory=lambda: defaultdict[str, set[Address]](set)
    )
    # What this machine has noted for itself.
    noted: dict[str, float] = field(default_factory=dict[str, float])
    since: float = 0
    # What each machine is called, and when it last said how things stand there, by our clock.
    names: dict[str, str] = field(default_factory=dict[str, str])
    heard: dict[str, float] = field(default_factory=dict[str, float])
    # What the machine itself has said it knows nothing of, when it was asked directly.
    none: set[str] = field(default_factory=set[str])
    # Of what this machine has noted itself that it has ended elsewhere.
    kept: set[str] = field(default_factory=set[str])
    # Which machines this one could not reach when it tried last, when that was, and why.
    lost: dict[str, tuple[float, str]] = field(
        default_factory=dict[str, tuple[float, str]]
    )
    # The same of those that it has asked directly, by the name that they have here.
    unreached: dict[str, tuple[float, str]] = field(
        default_factory=dict[str, tuple[float, str]]
    )

    # Derived once for this snapshot, not once for every result.
    replies: dict[Address, list[tuple[float, Address]]] | None = None
    history: handed_turns.History | None = None
    assignments: dict[Address, set[Address]] | None = None
    origins: dict[Address, set[Address]] | None = None
    received: dict[tuple[str, Address], float] = field(
        default_factory=dict[tuple[str, Address], float]
    )

    def assigned(self, who: Address) -> set[Address]:
        if self.assignments is None:
            self.assignments = defaultdict(set)
            self.origins = defaultdict(set)
            for one in self.board.words:
                self.assignments[self.now(one.writer)].add(self.now(one.lead))
            for child, parent in self.board.led.items():
                if parent != desk.NOBODY:
                    self.origins[self.now(child)].add(
                        who_hears.whose(self.board, parent)
                    )
        return self.assignments.get(self.now(who), set())

    @property
    def here(self) -> str:
        return self.board.here

    def ended(self, id_: str) -> bool:
        return bool((job := self.jobs.get(id_)) and job.ended)

    def told(self, id_: str) -> bool:
        """Whether anybody has read how this command ended. Only whoever handed it out or leads in their place ever does. Then it
        is over, whatever its machine says or doesn't say now."""
        return bool(self.read.get(id_))

    def now(self, address: Address) -> Address:
        """The same thread, wherever it is now."""
        return threads.follow(self.board.moves, address)

    def owner(self, one: Job | Out) -> Address:
        """Who handed it out, or who took over while it was out."""
        if isinstance(one, Out):
            return who_hears.whose(self.board, (self.here, one.thread), one.begun)
        # By our clock, as `when`.
        return who_hears.whose(self.board, one.giver, one.begun + one.when - one.ended)

    def giver(self, one: Job | Out) -> Address:
        """Only the end of a command can go up to a lead. Never transfer control of a running command."""
        who = self.owner(one)
        job = one if isinstance(one, Job) else self.jobs.get(one.id)
        if job and job.ended and not self.has_read(one.id, who):
            return who_hears.return_to(self.board, who, self.board.at - job.when)
        return who

    def hears(self, turn: Turn, waited: float | None = None) -> who_hears.Hears | None:
        """Who hears of this thread: whoever leads it, or whoever is above if that one can't hear it. Nobody, if a person has
        begun it or if nobody knows who did: then T3 shows it as it always has."""
        if not (lead := who_hears.leads(self.board, turn.who)):
            return None
        if turn.launch and self.board.led.get(turn.who) != turn.launch:
            return None
        if waited is None:
            waited = max(0.0, self.board.at - turn.ended) if turn.complete else 0.0  # fmt: skip
        hears = who_hears.of(self.board, turn.who, waited=waited)
        # The desk can also infer a parent from an old report, or fall back to a
        # previous assignment. Neither gives that desk the helper's last words.
        # Check every link, including the one above a stopped or settled lead.
        child = turn.who
        for parent in (*(who for who, _ in hears.passed), hears.whom):
            if not parent:
                break
            if parent != lead or not self._responsible(child, parent):
                return None
            if parent != hears.whom:
                child = parent
                lead = who_hears.leads(self.board, child)
        return hears

    def _responsible(self, child: Address, parent: Address) -> bool:
        if assigned := self.assigned(child):
            return who_hears.by_name(self.board, child) == parent and any(
                who_hears.whose(self.board, actor) == parent for actor in assigned
            )
        return bool(self.origins and self.origins.get(self.now(child)) == {parent})

    def tells(self, turn: Turn, mine: Address) -> bool:
        return bool((found := self.hears(turn)) and found.whom == mine)

    def of(self, mine: Address) -> list[Job]:
        return [job for job in self.jobs.values() if self.giver(job) == mine]

    def has_read(self, what: str, mine: Address) -> bool:
        """Whether this person has, also before they moved. Whoever took over from them is somebody else."""
        return any(who_hears.same(self.board, who, mine) for who in self.read.get(what, ()))  # fmt: skip

    def news(self, mine: Address) -> list[Job]:
        """What has ended and this one has not read yet, the oldest first."""
        new = [job for job in self.of(mine) if job.ended and not self.has_read(job.id, mine)]  # fmt: skip
        return sorted(new, key=lambda job: job.when)


# ---- The store ----------------------------------------------------------------------------------------------------------


def store(state: Path) -> Path:
    return state / "handed" / "handed.sqlite3"


def checked(id_: object) -> str:
    """An ID becomes the name of a folder and of a service, so it is one or it is refused."""
    if not isinstance(id_, str) or not ID.fullmatch(id_):
        raise No("handed_no_id", "This is no ID of something handed out.")
    return id_


def _folder(state: Path, id_: str) -> Path:
    return store(state).parent / "jobs" / id_


HOOK_S: Final = 0.1
"""So long a hook waits for somebody else who writes. All of them together have half a second."""


@contextmanager
def writing(state: Path, wait: float = 5) -> Generator[sqlite3.Connection]:
    with migration_view.writing(state, store(state), wait, also=_DDL) as db:
        yield db


@contextmanager
def reading(state: Path) -> Generator[sqlite3.Connection | None]:
    """As it is, or nothing where an older harness has made it and nobody has written since."""
    with migration_view.opened(store(state)) as db:
        ask = "SELECT 1 FROM sqlite_schema WHERE name = 'handed_clock'"
        yield db if db and db.execute(ask).fetchone() else None


def _jobs(state: Path, *, running: bool = False) -> list[Row]:
    with reading(state) as db:
        if db is None:
            return []
        db.row_factory = sqlite3.Row
        ask = "SELECT * FROM handed_jobs" + (" WHERE ended = 0" if running else "")
        rows = [dict(row) for row in db.execute(ask)]
    for row in rows:
        row |= {"waits": 0.0, "why": ""} if row["ended"] else _room(_folder(state, row["id"]))  # fmt: skip
    return rows


type Read = list[tuple[str, str, float]]
"""What was read, by which thread of this machine, and when."""


def _own(state: Path) -> tuple[list[Row], list[Out], list[Row], Read, dict[str, tuple[float, str]]]:  # fmt: skip
    with reading(state) as db:
        if db is None:
            return [], [], [], [], {}
        db.row_factory = sqlite3.Row
        out = [
            Out(*row)
            for row in db.execute(f"SELECT {', '.join(Out._fields)} FROM handed_out")
        ]
        home = [dict(row) for row in db.execute("SELECT * FROM handed_home")]
        read = [(id_, thread, at) for id_, thread, at in db.execute("SELECT id, thread, at FROM handed_read")]  # fmt: skip
        unreached = {row[0]: (row[1], row[2]) for row in db.execute("SELECT place, at, why FROM handed_unreached")}  # fmt: skip
    return _jobs(state), out, home, read, unreached


_SAID: Final = (
    "id giver kind name begun ended how code said result waited waits why".split()
)


PART: Final = "handed"
"""The part of the list of `neighbours` that has all of this. It is one of its own: an older harness keeps the number of a part
that it knows, leaves out what it doesn't know in it, and hands it on like that. One that it doesn't know it leaves alone."""


def everywhere(state: Path, now: float) -> list[Row]:
    """For the other machines: what runs here for anybody, and what has ended lately."""
    settle(state, now)
    jobs = _jobs(state)
    rows = [{key: job[key] for key in _SAID} for job in jobs if not job["ended"] or job["ended"] > now - KEPT_S]  # fmt: skip
    return sorted(rows, key=lambda row: -max(row["begun"], row["ended"]))[:MOST]


_parts: desk.Reports = {}
_history: dict[str, tuple[Row, float, list[Turn]]] = {}


def world(state: Path, here: str, now: float, board: desk.World | None = None) -> World:
    """What runs and what has ended, on all machines. What others have said went through the door of the list."""
    global _parts, _history
    current: desk.Reports = {}
    history: dict[str, tuple[Row, float, list[Turn]]] = {}
    found = World(board or desk.world(state, here))

    def add(machine: str, row: Row, shift: float) -> None:
        about = {key: row[key] for key in _SAID}
        about["giver"] = neighbours.address(row["giver"])
        found.jobs[row["id"]] = Job(**about, machine=machine, when=row["ended"] + shift)

    with suppress(*neighbours.broken(), zlib.error, LookupError, TypeError):
        with neighbours.opened(state, 0.2) as db:
            if db:
                machines = db.execute("SELECT id, name, heard FROM machines").fetchall()
                found.names = {id_: name for id_, name, _ in machines}
                # When it was met last, not when it last had something new to say.
                found.heard = {id_: heard for id_, _, heard in machines}
                ask = "SELECT id, tried, problem FROM lines WHERE problem <> '' AND id <> ''"
                found.lost = {id_: (tried, why) for id_, tried, why in db.execute(ask)}  # fmt: skip
                ask = "SELECT machine, at, said FROM parts WHERE name = ?"
                # harness: allow-loop-io the one part of each machine, of which a person has a handful
                for machine, at, packed in db.execute(ask, (PART,)).fetchall():
                    # One that is damaged takes nothing from the others.
                    with suppress(*neighbours.broken(), zlib.error, LookupError, TypeError, AttributeError):  # fmt: skip
                        said = desk.decoded(_parts, current, machine, packed)
                        shift = at - said["made"]
                        for row in said.get("jobs", ()) if machine != here else ():
                            add(machine, row, shift)
                        # A new receipt invalidates the desk, not the part it
                        # read. Reuse only this exact decoded part and clock.
                        old = _history.get(machine)
                        turns = (
                            old[2]
                            if old and old[0] is said and old[1] == shift
                            else _turns(machine, said, shift)
                        )
                        history[machine] = said, shift, turns
                        found.turns += turns
                        # An older publisher may have only a hook for a
                        # *newer*, still running turn. A different end clock
                        # alone can also be a late update of the same run.
                        if said.get(OUTCOMES) and said.get("turns"):
                            found.turns += _unbound(
                                machine, said, shift, found.board, turns
                            )
                        # Its own are read from the store.
                        for id_, thread in said.get("read", ()) if machine != here else ():  # fmt: skip
                            found.read[id_].add((machine, thread))
    _parts, _history = current, history
    jobs, out, home, read, found.unreached = _own(state)
    _reads(found, read)
    found.since = found.noted.get(BEGAN, now)
    for one in home:
        found.heard[one["machine"]] = max(found.heard.get(one["machine"], 0), one["at"])
        row = json.loads(one["said"])
        if row and row["ended"]:
            found.kept.add(one["id"])
        if not row:
            found.none.add(one["id"])
        elif not found.ended(one["id"]):
            add(one["machine"], row, one["shift"])
    for row in jobs:
        add(here, row, 0)
    found.out, found.heard[here] = {one.id: one for one in out}, now
    # By our clock, as `when`. The machine of one that still runs says it by its own.
    began = [((here, one.thread), one.begun) for one in out]
    began += [(job.giver, job.begun + job.when - job.ended) for job in found.jobs.values() if job.ended]  # fmt: skip
    alive = found.board.alive
    for giver, at in began:
        alive[giver] = max(alive.get(giver, 0), at)
    return found


def glimpse(state: Path, here: str, now: float) -> World:
    """`world` for whoever only reads between two steps (`desk.kept`)."""

    def make() -> World:
        # A remote handover changes the recipient before the usual desk
        # cache expires. Refresh the route and the evidence together.
        return world(state, here, now, desk.world(state, here, desk.HOOK_S))

    return desk.kept(
        f"handed {here}",
        state,
        make,
        store(state),
        desk.store(state),
        neighbours.store(state),
    )


def _turn(machine: str, row: Row, shift: float) -> Turn:
    wrote, over = (row[key] and row[key] + shift for key in ("wrote", "ended"))
    return Turn(
        (machine, row["thread"]),
        row["unit"],
        wrote,
        over,
        row["how"],
        row["said"],
        row["title"],
        row["wrote"],
        row.get("run", ""),
        float(row.get("requested", 0)),
        neighbours.address(row["launch"]) if row.get("launch") else None,
        row["began"] + shift if row.get("began") else 0,
        0 < row["ended"] <= row.get("since", 0),
        row.get("held", ""),
    )


def _turns(machine: str, said: Row, shift: float) -> list[Turn]:
    """The legacy current state and the run history overlap. Never count the last completion twice."""
    by_id: dict[str, Turn] = {}
    for row in said.get(OUTCOMES, ()):
        turn = _turn(machine, row, shift)
        if (other := by_id.get(turn.id)) and other != turn:
            turn = turn._replace(held="unproved", said="")
        by_id[turn.id] = turn
    outcomes = by_id.values()
    known = {turn.who for turn in outcomes}
    earlier = [_turn(machine, row, shift) for row in said.get("turns", ())]
    current = [turn for turn in earlier if turn.who not in known or not turn.ended]
    return [*current, *outcomes]


def _unbound(
    machine: str, said: Row, shift: float, board: desk.World, turns: list[Turn]
) -> list[Turn]:
    hooks = {
        (machine, row["thread"]): row
        for row in said["turns"]
        if row["how"]
        and row["ended"]
        and board.states.get((machine, row["thread"])) == "running"
    }
    if not hooks:
        return []
    older: set[Address] = set()
    for turn in turns:
        if turn.who in hooks:
            if not turn.run or max(turn.began, turn.ended) >= board.began.get(
                turn.who, 0
            ):
                del hooks[turn.who]
            else:
                older.add(turn.who)
    return [
        _turn(machine, hooks[who], shift)._replace(held="unproved", said="")
        for who in sorted(older & hooks.keys())
        if hooks[who]["ended"] + shift >= board.began[who]
    ]


def _reads(found: World, read: Read) -> None:
    found.history = None
    for id_, thread, at in read:
        if thread:
            found.read[id_].add((found.here, thread))
            found.received[id_, (found.here, thread)] = at
        else:
            found.noted[id_] = at


def read_here(state: Path, here: str, heard: Mapping[str, float], turns: Collection[Row], now: float, *, outcomes: Collection[Row] = ()) -> list[list[str]]:  # fmt: skip
    """What each thread of this machine has read, or was told by the thread itself if it leads that one. The others need it as
    soon as one of them has moved there or somebody there leads in its place, and that can be before this machine hears of it.
    So it is always said, and is no reason for an exchange. It goes by the messages and the turns that this look has found."""
    from harness_core import handed_turns

    found = world(state, here, now)
    found.board.heard = {
        (to, neighbours.address(sender)): when
        for (to, _, sender), when in (
            (pair.partition("\t"), at) for pair, at in heard.items()
        )
    }
    found.turns = [turn for turn in found.turns if turn.who[0] != here]
    found.turns += _turns(here, {"turns": turns, OUTCOMES: outcomes}, 0)
    when_ = {job.id: job.when for job in found.jobs.values()}
    who = {id_: {*found.read.get(id_, ())} for id_ in when_}
    for turn in found.turns:
        when_[turn.id] = turn.ended
        if turn.complete:
            who.setdefault(turn.id, set()).update(handed_turns.heard(found, turn))
            # Restoring the full source must not withdraw an earlier, less
            # specific receipt from the next holder's machine. Share exactly
            # the original key and actor, never a guessed run or attempt.
            for key, actor in handed_turns.legacy_receipts(found, turn):
                if actor[0] == here:
                    when_[key] = max(when_.get(key, 0), turn.ended)
                    who.setdefault(key, set()).add(actor)
    rows = [[id_, thread] for id_, all_ in who.items() for machine, thread in all_ if machine == here]  # fmt: skip
    return sorted(rows, key=lambda row: (-when_[row[0]], row))


def seen(state: Path, ids: Collection[str], now: float, thread: str = "", wait: float = 5, *, once: Collection[str] = (), clear: Collection[str] = ()) -> set[str]:  # fmt: skip
    """This thread has read it. Without one, this machine has noted it for itself."""
    if not ids:
        return set()
    packed = json.dumps([*ids])
    with writing(state, wait) as db:
        if thread:
            db.execute(
                """DELETE FROM handed_read WHERE id IN (
                       SELECT 'sending:' || value FROM json_each(?) UNION ALL SELECT value FROM json_each(?)
                   )""",
                (packed, json.dumps([*clear])),
            )
        # Only one person substitutes for the giver. The giver's own step
        # has its own receipt, even after the lead has heard the result.
        rows = db.execute(
            """INSERT OR IGNORE INTO handed_read SELECT value, ?, ? FROM json_each(?)
               WHERE value NOT IN (SELECT id FROM handed_read WHERE id IN (SELECT value FROM json_each(?)))
               RETURNING id""",
            (thread, now, packed, json.dumps([*once])),
        )
        return {row[0] for row in rows}


def pending(state: Path) -> set[str]:
    """A helper can disappear from the list before its command ends. Keep its lead in the exchange until then."""
    with reading(state) as db:
        if not db:
            return set()
        rows = db.execute(
            "SELECT DISTINCT thread FROM handed_out WHERE over = 0 AND id NOT IN (SELECT id FROM handed_read)"
        )
        return {row[0] for row in rows}


def _remember(state: Path, giver: Address, now: float) -> None:
    # A thread deleted before the next look takes its parent with it. When T3
    # is unavailable the usual look tries again for all pending commands.
    with suppress(OSError, sqlite3.Error, HarnessError):
        desk.remember(state, [giver[1]], now)


# ---- Whether it has begun at all, or waits for room -----------------------------------------------------------------------

CARRIES: Final = "HARNESS_HANDED"
"""For whatever a command calls: the folder of the command that was handed out."""


def room(why: str, over: bool = False) -> None:
    """`harness run` says that it waits, and why, or with nothing that it runs, or that it is `over`. For whoever handed out
    the command that it belongs to. A check that waits for its place neither runs nor is it late."""
    folder = Path(os.environ.get(CARRIES) or "/nonexistent")
    if not folder.is_dir():
        return
    at, now = folder / f"room.{os.getpid()}", time.time()
    with suppress(OSError, ValueError):
        since_, waited = 0.0, 0.0
        if at.exists():
            _, first, second, _ = at.read_text().split("\n", 3)
            since_, waited = float(first), float(second)
        if since_ and not why:
            since_, waited = 0.0, waited + now - since_
        elif why:
            since_ = since_ or now
        state = "over" if over else "waits" if why else "runs"
        fresh = at.with_name(f".{at.name}")
        fresh.write_text(f"{state}\n{since_}\n{waited}\n{threads.one_line(why, 160)}\n")
        fresh.rename(at)


def _room(folder: Path) -> Row:
    """How long a command has waited, and since when it does. If it has several runs at a time, it waits only if none of
    them runs."""
    waited, now_ = 0.0, list[tuple[str, float, float, str]]()
    for at in folder.glob("room.*"):
        with suppress(OSError, ValueError):
            state, since_, before, why = at.read_text().split("\n")[:4]
            if state == "over":
                waited += float(before)
            else:
                now_.append((state, float(since_), float(before), why))
    waits = [one for one in now_ if one[0] == "waits"]
    first = min(waits, key=lambda one: one[1]) if waits and len(waits) == len(now_) else ("", 0.0, 0.0, "")  # fmt: skip
    waited += max((before for _, _, before, _ in now_), default=0.0)
    return {"waited": waited, "waits": first[1], "why": first[3]}


# ---- Where it runs ------------------------------------------------------------------------------------------------------


def _systemd(*argv: str, seconds: float = 20) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    try:
        return subprocess.run(
            argv,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=seconds,
        )
    except FileNotFoundError:
        raise No("handed_no_manager", "This machine has no systemd, so nothing here can say how a command ended. Start it on another one: --on MACHINE.") from None  # fmt: skip
    except subprocess.TimeoutExpired:
        raise Unknown("handed_no_answer", "The service manager of this machine did not answer in time.") from None  # fmt: skip


def _prefix(state: Path) -> str:
    """Each state folder has services of its own. A test with a throwaway home never meets the real ones."""
    return f"harness-handed-{sha256(os.fsencode(state)).hexdigest()[:8]}-"


def _boot() -> str:
    with suppress(OSError):
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    return ""


def _surroundings() -> dict[str, str]:
    """What decides where the harness keeps its files. A service begins with none of it."""
    names = "HOME XDG_CONFIG_HOME XDG_STATE_HOME XDG_DATA_HOME XDG_CACHE_HOME T3CODE_HOME HARNESS_RADAR HARNESS_HANDED_CLOCK".split()
    return {name: os.environ[name] for name in names if os.environ.get(name)}


_LOAD: Final = "import sys; sys.path.append(sys.argv[1]); from harness_core.handed import came; came()"  # fmt: skip


STAYS: Final = "--property=KillMode=process"
"""For the service that tells an end. It ends with its look, and whoever that has started goes on: the one who sleeps until the
next stopped thread is due (`stopped.sleeps`), or the way to the owner's phone. Else systemd would end them as well, and at
night nobody would look again."""


def _came() -> list[str]:
    """The call that takes in what has ended here and tells it, by this very harness."""
    python = [sys.executable, "-I", "-S", "-B", "-c", _LOAD]
    return [*python, str(Path(__file__).parents[1])]


def _stopping(folder: Path) -> str:
    """ExecStop sees the cause *before* TimeoutStopSec can turn a slow shutdown into a second timeout."""
    # harness: allow-text it goes into the script that is run
    return f"""cd {shlex.quote(str(folder))} || exit
if [ "$SERVICE_RESULT" = success ] && [ -n "$MAINPID" ] && [ -n "$INVOCATION_ID" ] &&
   [ -f stopped ] && read -r requested < stopped && [ "$requested" = "$INVOCATION_ID" ]; then
    printf '%s\\n' "$INVOCATION_ID" > stopping
fi
"""


def _last_line(folder: Path) -> str:
    """The script that systemd runs after the command. First it writes the end down, which needs nothing but a shell."""
    # harness: allow-text it goes into the script that is run
    given = [f"export {shlex.join([f'{k}={v}'])}" for k, v in _surroundings().items()]
    names = [f"--setenv={name}" for name in _surroundings()]
    unit = f"--unit={_prefix(folder.parents[2])}tells-{folder.name}"
    tell = ["systemd-run", "--user", "--quiet", "--collect", unit, STAYS, *names, "--", *_came()]  # fmt: skip
    # harness: allow-text it goes into the script that is run
    at = shlex.quote(str(folder))
    return "\n".join(
        [
            *given,
            f"cd {at} || exit",
            'cause=""',
            'if [ -n "$INVOCATION_ID" ] && [ -f stopping ] && read -r id < stopping && [ "$id" = "$INVOCATION_ID" ]; then cause=stopping; fi',
            'printf "%s\\n" "$SERVICE_RESULT" "$EXIT_CODE" "$EXIT_STATUS" "$(date +%s)" "$cause" > ended.new && mv ended.new ended',
            # harness: allow-text it goes into the script that is run
            f"exec {shlex.join(tell)}",
            "",
        ]
    )


def _escaped(path: Path) -> str:
    """As one word of a line of a service. The manager puts variables into it before it runs."""
    said = str(path).replace("\\", "\\\\").replace('"', '\\"')
    return f'"{said.replace("$", "$$")}"'


def _lingers() -> bool:
    user = str(os.getuid())
    found = _systemd("loginctl", "show-user", user, "--property=Linger", "--value")
    return found.returncode != 0 or found.stdout.strip() != "no"


_LEFT: Final = """at=/sys/fs/cgroup$(sed -n 's/^0:://p' /proc/self/cgroup)/cgroup.procs
while read -r one; do [ "$one" = $$ ] || ps -o comm= -p "$one"; done < "$at" 2> /dev/null > {}"""
"""What the command has started and not waited for. It is ended with the service, and nobody may take it for finished."""


def begin(state: Path, ask: Mapping[str, Any], now: float) -> Row:
    """Start a command here as a service of its own. It goes on when whoever asked is gone, and says itself how it ended."""
    id_, giver, name = checked(ask["id"]), str(ask["giver"]), str(ask["name"])
    where, longest = Path(ask["folder"] or Path.home()).expanduser(), float(ask["longest"])  # fmt: skip
    # Only the receiver knows the base for a remote relative directory.
    # Check, execute and later look for the result under the same absolute path.
    if not where.is_absolute():
        where = Path.home() / where
    if not where.is_dir():
        raise No("handed_no_folder", f"There is no folder {where} here.")
    if not _lingers():
        raise No("handed_no_linger", "This user's services end when nobody is signed in. Once: `loginctl enable-linger`.")  # fmt: skip
    folder, unit = _folder(state, id_), f"{_prefix(state)}{id_}.service"
    # Whoever looks for it later is in another folder.
    promised = str(where / Path(ask["promised"]).expanduser()) if ask["promised"] else ""  # fmt: skip
    _tidy(state, now)
    with writing(state) as db:
        done = db.execute(
            "INSERT OR IGNORE INTO handed_jobs(id, giver, kind, name, boot, promised, begun) VALUES(?, ?, ?, ?, ?, ?, ?)",
            (id_, giver, COMMAND, name, _boot(), promised, now),
        )
        if not done.rowcount:
            # Whoever asked got no answer and asks again. It runs, or has run.
            return {"ok": True, "id": id_, "again": True}
    try:
        files.ensure_private_dir(folder, base=state)
        script = [
            # harness: allow-text it goes into the script that is run
            *(f"export {shlex.join([f'{k}={v}'])}" for k, v in _surroundings().items()),
            # harness: allow-text it goes into the script that is run
            f"exec > {shlex.quote(str(folder / 'out.log'))} 2>&1 < /dev/null",
            # Keep the original invocation even if the manager reuses the unit.
            # harness: allow-text it goes into the script that is run
            f'(set -C; printf "%s\\n" "$INVOCATION_ID" > {shlex.quote(str(folder / "invocation"))})',
            'export PATH="$HOME/.local/bin:$PATH"',
            # harness: allow-text it goes into the script that is run
            f"export {CARRIES}={shlex.quote(str(folder))}",
            # harness: allow-text it goes into the script that is run
            f"cd {shlex.quote(str(where))} || exit 127",
            # harness: allow-text it goes into the script that is run
            f"/bin/bash {shlex.quote(str(folder / 'command.sh'))}",
            "code=$?",
            # harness: allow-text it goes into the script that is run
            _LEFT.format(shlex.quote(str(folder / "left"))),
            "exit $code",
            "",
        ]
        (folder / "command.sh").write_text(f"{ask['command']}\n")
        (folder / "run.sh").write_text("\n".join(script))
        (folder / "stop.sh").write_text(_stopping(folder))
        (folder / "end.sh").write_text(_last_line(folder))
        group = () if ask.get("full_speed") else (f"--slice={GIVES_WAY}",)
        if group:
            # Each time, because it is gone after a restart. Where it can't be set, or not in time, the job begins all the same.
            with suppress(Unknown):
                _systemd("systemctl", "--user", "set-property", "--runtime", GIVES_WAY, *WEIGHTS, seconds=5)  # fmt: skip
        started = _systemd(
            *("systemd-run", "--user", "--quiet", "--collect", f"--unit={unit}"),
            *group,
            *("--service-type=exec", f"--description=Handed out: {name}"),
            f"--property=RuntimeMaxSec={max(1, round(longest))}",
            f"--property=TimeoutStopSec={STOP_S}",
            "--property=OOMPolicy=kill",
            f"--property=ExecStop=-/bin/sh {_escaped(folder / 'stop.sh')}",
            f"--property=ExecStopPost=/bin/sh {_escaped(folder / 'end.sh')}",
            *("--", "/bin/bash", str(folder / "run.sh").replace("$", "$$")),
        )
    except Unknown:
        raise  # It may have begun. The next look finds out.
    except BaseException:
        _never(state, id_)
        raise
    if started.returncode:
        _never(state, id_)
        why = threads.one_line(started.stderr, 200)
        raise No("handed_not_begun", f"It did not begin: {why}")
    return {"ok": True, "id": id_, "log": str(folder / "out.log")}


def _never(state: Path, id_: str) -> None:
    with writing(state) as db:
        db.execute("DELETE FROM handed_jobs WHERE id = ? AND ended = 0", (id_,))


def _tidied(state: Path) -> float:
    with reading(state) as db:
        ask = "SELECT max(at) FROM handed_read WHERE id = ? AND thread = ''"
        # Where there is no store nothing is old.
        return (db.execute(ask, (TIDIED,)).fetchone()[0] or 0.0) if db else math.inf


def _tidy(state: Path, now: float) -> None:
    """Once a day: what ended long ago goes, and what it had printed long before that. The files first, and while nobody waits for
    the store."""
    if _tidied(state) > now - OLD_S:
        return
    import shutil

    # Before the store is read: whoever begins one writes it down first, and makes its folder then.
    folders = [*_folder(state, "").glob("*")]
    with reading(state) as db:
        jobs = dict(db.execute("SELECT id, ended FROM handed_jobs")) if db else {}
    for folder in folders:
        with suppress(OSError):
            # One that never began has a folder and nothing in the store.
            ended_ = jobs.get(folder.name, folder.stat().st_mtime)
            if 0 < ended_ < now - PRINTED_S:
                shutil.rmtree(folder, ignore_errors=True)
    with writing(state) as db:
        db.execute("DELETE FROM handed_jobs WHERE ended > 0 AND ended < ?", (now - KEPT_S,))  # fmt: skip
        db.execute("DELETE FROM handed_out WHERE begun < ?", (now - 2 * KEPT_S,))
        db.execute("DELETE FROM handed_home WHERE at < ?", (now - 2 * KEPT_S,))
        db.execute("DELETE FROM handed_read WHERE at < ? AND id NOT IN (?, ?)", (now - 3 * KEPT_S, BEGAN, OUTCOMES))  # fmt: skip
        db.execute("DELETE FROM handed_ends WHERE ended < ?", (now - KEPT_S,))
        db.execute("DELETE FROM handed_turns WHERE max(began, ended, wrote) < ?", (now - KEPT_S,))  # fmt: skip
        db.execute("INSERT OR REPLACE INTO handed_read VALUES(?, '', ?)", (TIDIED, now))


def _how(
    result: str, code: str, status: str, stopped: bool, *, stopping: bool = False
) -> tuple[str, int | None]:
    """What the service manager says of an end, in our words, and the exit code. A negative one is a signal."""
    # A concurrent stop request cannot override an explicit cause from the service manager.
    if result == "timeout":
        if stopped and stopping:
            return STOPPED, None
        return TIME, None
    if result == "oom-kill":
        return MEMORY, None
    # A shell reports 143 for a command terminated by SIGTERM. Keep other normal exits.
    if stopped and (code != "exited" or status == "143"):
        return STOPPED, None
    if code == "exited" and status.isdigit():
        return FINISHED if status == "0" else FAILED, int(status)
    if result == "success":
        # Somebody has ended the service from outside, and it went without complaint.
        return STOPPED, None
    with suppress(KeyError):
        return FAILED, -signal.Signals[f"SIG{status}"].value
    return FAILED, None


def line(said: str) -> str:
    """What it has said at its end, for a line of ours. It goes to other machines, so what looks like a password stays here."""
    from harness_core import credential_text

    # As a whole, before it is cut: half a key would not look like one.
    return HIDDEN if credential_text.find(said) else threads.one_line(said, 200)


def _printed(folder: Path) -> str:
    """The last line that it printed."""
    try:
        with open(folder / "out.log", "rb") as log:
            log.seek(max(0, log.seek(0, os.SEEK_END) - TAIL))
            text = log.read().decode(errors="replace")
    except OSError:
        return ""
    from harness_core import credential_text

    text = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", text)
    lines = [one for one in text.splitlines() if one.strip()]
    last, text = "".join(lines[-1:]), "\n".join(lines)
    # What it is may stand in the line before, as after a question for a password. So the last line is not judged alone.
    if any(one.end > len(text) - len(last) for one in credential_text.find(text)):
        return HIDDEN
    return line(last)


def _promised(path: str) -> str:
    """Whether the file is there that was to come. That says nothing about what is in it."""
    if not path:
        return ""
    try:
        size = Path(path).expanduser().stat().st_size
    except OSError:
        return f"{path} is NOT there"
    return f"{path} is there, {size:,} bytes" if size else f"{path} is there, but EMPTY"


def _behind(folder: Path) -> str:
    """What it had started and not waited for."""
    with suppress(OSError):
        names = (folder / "left").read_text().split()
        # The shell looks with a program of its own.
        return ", ".join(sorted({threads.one_line(name, 30) for name in names} - {"ps", "sed"})[:3])  # fmt: skip
    return ""


def settle(state: Path, now: float, asks: bool = True) -> int:
    """Take in what has ended here, and find what is gone without a word. Returns how many there were.

    Without `asks` the service manager is left alone: a hook has half a second for everything."""
    still = _jobs(state, running=True)
    if not still:
        return 0
    old = asks and any(now - job["begun"] > FRESH_S and job["boot"] for job in still)
    alive = _alive(state) if old else None
    rows: list[tuple[Any, ...]] = []
    for job in still:
        folder = _folder(state, job["id"])
        at = now
        # After the services were asked, so that one that ends just now is not taken for gone.
        with suppress(OSError, ValueError):
            result, code, status, when, *extra = (
                (folder / "ended").read_text().splitlines()
            )
            at = float(when)
            how, number = _how(
                result,
                code,
                status,
                (folder / "stopped").exists(),
                stopping=extra == ["stopping"],
            )
            left = _behind(folder)
            how = LEFT if left and how == FINISHED else how
            more = ". ".join(filter(None, (_promised(job["promised"]), left and f"Left running: {left}")))  # fmt: skip
            waited = job["waited"] + (at - job["waits"] if job["waits"] else 0)
            rows.append((at, how, number, _printed(folder), more, waited, job["id"]))
            continue
        # What says its end itself has no service, so nobody can find it gone.
        if alive is None or not job["boot"] or now - job["begun"] <= FRESH_S or job["id"] in alive:  # fmt: skip
            continue
        why = "the machine was restarted meanwhile" if job["boot"] != _boot() else ""
        rows.append((at, GONE, None, why, _promised(job["promised"]), 0.0, job["id"]))  # fmt: skip
    if rows:
        with writing(state, 5 if asks else HOOK_S) as db:
            db.execute(
                """UPDATE handed_jobs SET ended = value ->> 0, how = value ->> 1, code = value ->> 2,
                          said = value ->> 3, result = value ->> 4, waited = value ->> 5
                   FROM json_each(?) WHERE handed_jobs.id = value ->> 6 AND ended = 0""",
                (json.dumps(rows),),
            )
    return len(rows)


def _alive(state: Path) -> set[str] | None:
    """Of which jobs a service is still there, in one question however many there are. None if nobody can say."""
    prefix = _prefix(state)
    try:
        asked = _systemd("systemctl", "--user", "list-units", "--all", "--plain", "--no-legend", "--full", f"{prefix}*.service")  # fmt: skip
    except No:
        return None
    if asked.returncode:
        return None
    units = [line.split()[0] for line in asked.stdout.splitlines() if line.split()]
    return {unit.removeprefix(prefix).removesuffix(".service") for unit in units}


def stop(state: Path, id_: str) -> Row:
    """End a command that runs here. It says so itself, as after every other end."""
    folder = _folder(state, id_)
    with reading(state) as db:
        job = db.execute("SELECT boot FROM handed_jobs WHERE id = ? AND ended = 0", (id_,)).fetchone() if db else None  # fmt: skip
    if job is None:
        raise No("handed_not_running", "It does not run any more.")
    (stopped := folder / "stopped").touch(0o600)
    # A legacy unit has no invocation file. A stop request alone is never evidence against a timeout.
    if job[0] and job[0] == _boot():
        with suppress(FileNotFoundError):
            invocation = (folder / "invocation").read_bytes()
            if re.fullmatch(rb"[0-9a-f]{32}\n", invocation):
                stopped.write_bytes(invocation)
    done = _systemd("systemctl", "--user", "stop", f"{_prefix(state)}{id_}.service", seconds=STOP_S + 15)  # fmt: skip
    if done.returncode:
        # It goes on, or was through just before. Its end is its own then, whenever that is.
        stopped.unlink(missing_ok=True)
        raise No("handed_not_stopped", f"It could not be stopped: {threads.one_line(done.stderr, 200)}")  # fmt: skip
    return {"ok": True, "id": id_}


def show(state: Path, id_: str, lines: int) -> Row:
    """The end of what it has printed, for whoever wants more than the last line."""
    try:
        with open(_folder(state, id_) / "out.log", "rb") as log:
            log.seek(max(0, log.seek(0, os.SEEK_END) - 400 * lines))
            text = log.read().decode(errors="replace").splitlines()
    except FileNotFoundError:
        raise No("handed_no_output", "It has printed nothing, or it ended more than two days ago. Only how it ended is kept longer.") from None  # fmt: skip
    return {"ok": True, "id": id_, "lines": text[-lines:]}


def begins(state: Path, giver: Address, name: str, now: float) -> str:
    """For a script that is started in another way. It says its end itself, with `ends`."""
    _remember(state, giver, now)
    id_ = token_hex(6)
    _tidy(state, now)
    with writing(state) as db:
        if db.execute("SELECT 1 FROM handed_jobs WHERE name = ? AND ended = 0", (name,)).fetchone():  # fmt: skip
            raise No("handed_twice", f"Something called {name} is still out. Take another name, or end that one first.")  # fmt: skip
        # Without a boot: no service belongs to it, so nobody can find it gone.
        db.execute(
            "INSERT INTO handed_jobs(id, giver, kind, name, boot, promised, begun) VALUES(?, ?, ?, ?, '', '', ?)",
            (id_, "\t".join(giver), COMMAND, name, now),
        )
        db.execute(
            "INSERT INTO handed_out(id, thread, kind, name, place, begun, longest, sure) VALUES(?, ?, ?, ?, '', ?, 0, ?)",
            (id_, giver[1], COMMAND, name, now, now),
        )
    watch(state, now)
    return id_


def ends(state: Path, name: str, code: int, said: str, result: str, now: float) -> str:
    with writing(state) as db:
        ask = "SELECT id FROM handed_jobs WHERE ended = 0 AND boot = '' AND (name = ?1 OR id = ?1)"
        row = db.execute(ask, (name,)).fetchone()
        if not row:
            raise No("handed_not_out", f"Nothing called {name} is out on this machine.")
        db.execute(
            "UPDATE handed_jobs SET ended = ?, how = ?, code = ?, said = ?, result = ? WHERE id = ?",
            (now, FAILED if code else FINISHED, code, said, result, row[0]),
        )
    return str(row[0])


# ---- The way to the other machine ---------------------------------------------------------------------------------------

THERE: Final = 'exec "$HOME/.local/bin/harness" handed-there'
_WHY: Final = {
    2: "its harness is too old for this",
    126: "its harness can't be started by the user of this connection",
    127: "there is no harness there",
}
_NEVER: Final = re.compile(
    r"^ssh: (connect to|Could not resolve)|Permission denied \(|Host key verification failed",
    re.MULTILINE,
)
"""What SSH says if it never got as far as a command."""


def tell(state: Path, ids: Collection[str]) -> Row:
    """How these stand here. For whoever handed them out, if the exchange has not brought it."""
    now = time.time()
    settle(state, now)
    rows = [{key: job[key] for key in _SAID} for job in _jobs(state) if job["id"] in ids]  # fmt: skip
    return {"ok": True, "machine": threads.machine(), "now": now, "jobs": rows}


def _message(state: Path, ask: Row) -> Row:
    from harness_core import kept_messages

    return kept_messages.take(state, ask)


def _of(module: str, what: str) -> Callable[[Path, Row], Row]:
    """What another part needs done on this machine for one that asks."""

    def does(state: Path, ask: Row) -> Row:
        return getattr(import_module(f"harness_core.{module}"), what)(state, ask)

    return does


DOES: Final[Mapping[str, Callable[[Path, Row], Row]]] = {
    "limits": limits_read.grant,
    "tell": lambda state, ask: tell(state, ask["ids"]),
    "begin": lambda state, ask: begin(state, ask, time.time()),
    "stop": lambda state, ask: stop(state, checked(ask["id"])),
    "show": lambda state, ask: show(state, checked(ask["id"]), int(ask["lines"])),
    "message": _message,
    "ticket": _of("ticket_starts", "heard"),
    "ticket-thread": _of("ticket_starts", "begins"),
    "ticket-thread-stop": _of("ticket_starts", "ends"),
    "reader-begins": _of("fresh_readers", "begins"),
    "reader-stands": _of("fresh_readers", "stands"),
    "reader-ends": _of("fresh_readers", "ends"),
    "reader-waits": _of("fresh_readers", "tells"),
}


def there(config: paths.HarnessPaths, place: str, ask: Row) -> Row:
    """Let a machine do one of `DOES`. Here if no place is named. Without an answer nobody knows whether it did."""
    if not place:
        return DOES[ask["do"]](config.state, ask)
    from harness_core import machines

    row = machines.load(config).get(place)
    if row is None:
        known = ", ".join(sorted(machines.load(config))) or "none"
        raise No("handed_no_machine", f"No machine is called {place} in host.toml. There are: {known}.")  # fmt: skip
    reach = machines.reach(row)
    first = f"{THERE}\n" if reach.shell else ""
    try:
        done = subprocess.run(
            [*reach.reach, reach.shell or THERE],
            input=first + json.dumps(ask),
            capture_output=True,
            text=True,
            errors="replace",
            timeout=ANSWER_S,
            start_new_session=True,
        )
    except subprocess.TimeoutExpired:
        raise Unknown("handed_no_answer", f"{place} did not answer in {ANSWER_S} s.") from None  # fmt: skip
    if why := _WHY.get(done.returncode):
        raise No("handed_not_there", f"Nothing was done on {place}: {why}.")
    try:
        said: Row = json.loads(done.stdout.replace("\0", "").strip().splitlines()[-1])
        if said["ok"]:
            return said
        refusal = str(said["said"])
    except ValueError, LookupError, TypeError:
        if done.returncode == 255 and _NEVER.search(done.stderr):
            raise No("handed_not_there", f"{place} can't be reached, so nothing was done there.") from None  # fmt: skip
        raise Unknown("handed_no_answer", f"The connection to {place} broke off without an answer.") from None  # fmt: skip
    raise (Unknown if said.get("unknown") else No)(
        str(said["code"]), f"{place}: {refusal}"
    )


def fetch(config: paths.HarnessPaths, now: float) -> None:
    """Ask each machine directly where something is out of which nobody has heard. It needs neither T3 nor the exchange."""
    from harness_core.neighbours_list import plain_jobs

    state = config.state
    found = world(state, threads.machine(), now)
    where: dict[str, list[str]] = defaultdict(list)
    for one in found.out.values():
        if one.place and not one.over and not found.told(one.id) and not found.ended(one.id):  # fmt: skip
            where[one.place].append(one.id)
    rows: list[tuple[str, str, float, float, str]] = []
    lost: dict[str, str] = {}
    # harness: allow-loop-io one question for each machine that has something of ours, a handful at most
    for place, ids in where.items():
        try:
            said = there(config, place, {"do": "tell", "ids": ids})
            jobs = {job["id"]: job for job in plain_jobs(said["jobs"])}
            machine, shift = str(said["machine"]) or place, time.time() - float(said["now"])  # fmt: skip
        except (HarnessError, ValueError, LookupError, TypeError) as exc:
            # What stands there now nobody knows, and the list says since when.
            lost[place] = threads.one_line(getattr(exc, "said", "") or "no answer that can be read", 160)  # fmt: skip
            continue
        rows += [(id_, machine, shift, now, json.dumps(jobs.get(id_))) for id_ in ids]
    if where or found.unreached:
        with writing(state) as db:
            db.executemany("INSERT OR REPLACE INTO handed_home VALUES(?, ?, ?, ?, ?)", rows)  # fmt: skip
            db.execute("DELETE FROM handed_unreached")
            db.executemany("INSERT INTO handed_unreached VALUES(?, ?, ?)", [(place, now, why) for place, why in lost.items()])  # fmt: skip


def serve(argv: Sequence[str] = ()) -> int:
    """The other end of `there` and of `in_time.ask`, started over ssh by a machine of the same owner."""
    from harness_core import in_time

    said: Row
    try:
        # Not to the end: whoever waits for the answer keeps the way open and says more.
        line = in_time.Line(sys.stdin.fileno(), sys.stdout.fileno())
        ask = cast(Row, json.loads(line.hears() or ""))
        if ask["do"] in in_time.DOES:
            in_time.answer(paths.resolve().state, ask, line)
            return 0
        if ask["do"] not in DOES:
            raise No("handed_older", "Its harness is older and doesn't know this yet.")
        said = DOES[ask["do"]](paths.resolve().state, ask)
    except No as exc:
        said = {"ok": False, "code": exc.code, "said": exc.said, "unknown": isinstance(exc, Unknown)}  # fmt: skip
    except (OSError, sqlite3.Error, HarnessError, ValueError, LookupError) as exc:
        name = exc.code if isinstance(exc, HarnessError) else type(exc).__name__
        said = {"ok": False, "code": "handed_failed", "said": f"It failed there ({name}).", "unknown": True}  # fmt: skip
    print(json.dumps(said))
    return 0


def _has_target(db: sqlite3.Connection) -> bool:
    return any(
        row[1] == "target" for row in db.execute("PRAGMA table_info(handed_out)")
    )


def targets(state: Path, ids: Collection[str]) -> dict[str, str]:
    """Only the manual recap needs this evidence. Old stores stay readable and unchanged."""
    if not ids:
        return {}
    with reading(state) as db:
        if db is None or not _has_target(db):
            return {}
        query = """SELECT id, target FROM handed_out
                   WHERE target IS NOT NULL AND id IN (SELECT value FROM json_each(?))"""
        return dict(db.execute(query, (json.dumps(list(ids)),)))


def hand_out(
    config: paths.HarnessPaths,
    mine: Address,
    name: str,
    command: str,
    now: float,
    *,
    place: str = "",
    folder: str = "",
    longest: float = LIMIT_S,
    promised: str = "",
    by: float = 0,
    counts: str = "",
    full_speed: bool = False,
) -> Row:
    """Start a command, here or on another machine, and keep the line that stays open until its end has been read."""
    _remember(config.state, mine, now)
    id_ = token_hex(6)
    with writing(config.state) as db:
        # The existing immediate transaction serializes the first two writers.
        # Older writers name their columns and leave target unknown.
        if not _has_target(db):
            db.execute("ALTER TABLE handed_out ADD COLUMN target TEXT")
        db.execute(
            """INSERT INTO handed_out(id, thread, kind, name, place, begun, longest, by, folder, target)
               VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                id_,
                mine[1],
                COMMAND,
                name,
                place,
                now,
                longest,
                by,
                counts,
                folder if counts else None,
            ),
        )
    ask = {
        **{"do": "begin", "id": id_, "giver": "\t".join(mine), "name": name},
        **{"command": command, "folder": folder, "longest": longest},
        **{"promised": promised, "full_speed": full_speed},
    }
    try:
        said = there(config, place, ask)
        with writing(config.state) as db:
            db.execute(
                "UPDATE handed_out SET sure = ? WHERE id = ?", (time.time(), id_)
            )
        watch(config.state, now, min(by + 1, AGAIN_S) if by else 0)
        return said
    except Unknown:
        watch(config.state, now)
        raise
    except BaseException:
        with writing(config.state) as db:
            db.execute("DELETE FROM handed_out WHERE id = ?", (id_,))
        raise


# ---- How it is told -----------------------------------------------------------------------------------------------------

HEAD: Final = "What you handed out has come back:"
_ALL: Final = "Read the last day's job details with `harness handed --recent`."


def ended(job: Job, world_: World) -> str:
    """One end in one line."""
    # As whoever handed it out calls the machine.
    place = one.place if (one := world_.out.get(job.id)) else world_.names.get(job.machine, "another machine")  # fmt: skip
    where = f" on {place}" if place and job.machine != world_.here else ""
    code = ""
    if job.code:
        code = f" (exit {job.code})" if job.code > 0 else f" (signal {-job.code})"
    last = f" {job.said}." if job.how == GONE and job.said else ""
    if job.said and not last:
        last = f" Its last line {job.said}." if job.said == HIDDEN else f' Its last line: "{job.said}".'  # fmt: skip
    result = f" {job.result}." if job.result else ""
    seconds = max(0.0, job.ended - job.begun)
    took = f"{seconds:.0f} s" if seconds < 90 else since(seconds)
    if job.waited >= 60:
        took += f" ({since(job.waited)} of it waiting for room)"
    more = f" More: `harness handed show {job.id[:6]}`." if job.how != FINISHED else ""
    return f"{job.name}{where} {HOW[job.how]}{code} after {took} [{job.id[:6]}].{last}{result}{more}"


class News(NamedTuple):
    """One line, and what counts as read once it is said."""

    ids: list[str]
    text: str
    # It is no reason to wake anybody.
    waits: bool = False


def _back(
    found: World, mine: Address, now: float, *, at_step: bool = False
) -> tuple[list[News], float]:
    """All that has come back to a thread and that it has not read, commands first. And in how many seconds there may be more."""
    from harness_core import handed_turns

    lines: list[News] = []
    # Whoever led until now has read it already, or was told. Whoever hears in their place gets one line for all of that.
    before: list[tuple[float, str, str]] = []
    for job in found.news(mine):
        if not found.told(job.id) or (at_step and found.now(job.giver) == mine):
            owner = found.owner(job)
            why = ""
            if owner != mine:
                name = desk.unit_of(found.board.titles.get(owner, (owner[1], 0))[0])
                why = f"{name} handed this out and cannot hear the result. "
            lines.append(News([job.id], why + ended(job, found)))
        elif (
            now - job.when < OLD_S
            and found.now(job.giver) != mine
            and not found.has_read("notice:" + job.id, mine)
        ):
            before.append((job.when, job.id, job.name))
    quiet, soon = handed_turns.silent(found, mine, now, at_step=at_step)
    fresh: list[Turn] = []
    uncertain: list[Turn] = []
    earlier: list[Turn] = []
    inspect: list[Turn] = []
    for turn in quiet:
        if not handed_turns.proven(found, turn) or handed_turns.uncertain_failure(
            found, turn
        ):
            inspect.append(turn)
        elif handed_turns.heard(found, turn):
            before.append((turn.ended, turn.id, turn.unit))
        elif handed_turns.earlier_receipt(found, turn):
            if at_step:
                uncertain.append(turn)
        elif at_step and (
            handed_turns.explained(found, turn, mine)
            or turn.how != handed_turns.ERROR
            and not handed_turns.by_hand(turn, found)
            and (turn.ended <= found.since or handed_turns.backfill(found, turn, now))
        ):
            earlier.append(turn)
        elif at_step or not handed_turns.by_hand(turn, found):
            fresh.append(turn)
    if len(fresh) > SHOWN:
        # This announces the available details. A notice is not a read receipt for any of them.
        lines.append(
            News(
                [
                    key
                    for turn in fresh
                    for key in handed_turns.shown(found, turn, count=True)
                ],
                "Helper turns ended. " + handed_turns.pointer(fresh, found),
            )
        )
    else:
        lines += [
            News(
                handed_turns.shown(found, turn),
                handed_turns.line(turn, found, now),
                handed_turns.by_hand(turn, found),
            )
            for turn in fresh
        ]
    if inspect:
        reasons = ", ".join(
            dict.fromkeys(handed_turns.reason(turn) for turn in inspect)
        )
        why = (
            f"Failure update ({reasons}). An earlier receipt may predate the failure."
            if any(handed_turns.uncertain_failure(found, turn) for turn in inspect)
            else f"Check the helper reports ({reasons})."
        )
        lines.append(
            News(
                [handed_turns.inspection_key(turn) for turn in inspect],
                f"{why} {handed_turns.pointer(inspect, found)}",
                True,
            )
        )
    if uncertain:
        lines.append(
            News(
                [
                    key
                    for turn in uncertain
                    for key in handed_turns.shown(found, turn, count=True)
                ],
                "An earlier receipt did not identify the run. "
                + handed_turns.pointer(uncertain, found),
                True,
            )
        )
    if earlier:
        lines.append(
            News(
                [
                    key
                    for turn in earlier
                    for key in handed_turns.shown(found, turn, count=True)
                ],
                "Earlier helper results remain unread. "
                + handed_turns.pointer(earlier, found),
                True,
            )
        )
    more, wait = _open(found, mine, now)
    lines += [News([key], text) for key, text in more if not found.has_read(key, mine)]
    if before:
        before.sort(reverse=True)
        names = ", ".join(dict.fromkeys(name for _, _, name in before[: 2 * SHOWN]))
        last, all_ = (
            since(now - before[0][0]),
            ["notice:" + id_ for _, id_, _ in before],
        )
        lines.append(News(all_, f"{len(before)} ended earlier, the last one {last} ago, and that went to whoever led until now: {names}. `harness handed --recent` shows how.", True))  # fmt: skip
    return lines, min(filter(None, (soon, wait)), default=0.0)


def _open(found: World, mine: Address, now: float) -> tuple[list[tuple[str, str]], float]:  # fmt: skip
    """What is still out and takes too long, or lies where nobody can look. Each is said once, for each time that the machine
    is lost. And in how many seconds the next one should be through."""
    lines: list[tuple[str, str]] = []
    waits: list[float] = []
    # By the name of the machine: what is out there, and when it was heard last.
    where: dict[str, list[str]] = defaultdict(list)
    at = {name: id_ for id_, name in found.names.items()}
    heard: dict[str, float] = defaultdict(float)
    for one in sorted(found.out.values(), key=lambda one: one.begun):
        if found.giver(one) != mine or one.over or found.told(one.id) or found.ended(one.id):  # fmt: skip
            continue
        if one.place:
            where[one.place].append(one.name)
            # Without an answer to the start, what counts is how long nobody has heard anything.
            heard[one.place] = max(heard[one.place], one.sure or one.begun)
        job, place = found.jobs.get(one.id), f" on {one.place}" if one.place else ""
        if job and job.waits:
            # Neither running nor late. By the clock of whoever handed it out.
            if now - (one.begun + job.waits - job.begun) >= AGAIN_S:
                lines.append((f"room:{one.id}", f"{one.name}{place} {stands(one, found, now)} [{one.id[:6]}]."))  # fmt: skip
            continue
        left = one.begun + one.by + (job.waited if job else 0) - now
        if one.by and left > 0:
            waits.append(left)
        elif one.by:
            lines.append((f"late:{one.id}", f"{one.name}{place} should have been through after {since(one.by)}: {stands(one, found, now)} [{one.id[:6]}]."))  # fmt: skip
    from harness_core import handed_turns

    for turn in handed_turns.history(found).pending:
        if found.tells(turn, mine):
            machine = found.now(turn.who)[0]
            if machine != found.here and machine in found.names:
                where[found.names[machine]].append(turn.unit)
    for place, names in where.items():
        machine = at.get(place, place)
        last = max(heard[place], found.heard.get(machine, 0.0))
        # Only if this machine has tried, so long after the last word. One that was asleep itself has heard nobody either, and
        # what went wrong before the last word says nothing.
        tried, why = max(found.unreached.get(place, (0.0, "")), found.lost.get(machine, (0.0, "")))  # fmt: skip
        if not last or tried - last <= LOST_S:
            continue
        # The same silence, however exactly the others know since when.
        told = [key for key in found.read if key.startswith(f"lost:{place}:") and found.has_read(key, mine)]  # fmt: skip
        if not any(abs(float(key.rpartition(":")[2]) - last) < 2 * FRESH_S for key in told):  # fmt: skip
            lines.append((f"lost:{place}:{round(last)}", f"Nobody knows how these stand: {', '.join(names[:SHOWN])}. {place} was last heard {since(now - last)} ago ({why.rstrip('.')})."))  # fmt: skip
    return lines, min(waits, default=0.0)


def _step(
    found: World, mine: Address, now: float, room: int
) -> tuple[list[News], int, list[str]]:
    # It takes a step just now, whatever the last look has seen.
    found.board.states[mine] = "running"
    found.board.done.discard(mine)
    news, _ = _back(found, mine, now, at_step=True)
    ids, left = list[str](), room - len(HEAD) - 60
    shown = 0
    for one in news[:SHOWN]:
        if len(one.text) + 2 >= left:
            break
        left -= len(one.text) + 3
        ids += one.ids
        shown += 1
    return news, shown, ids


def between(state: Path, thread: str, now: float, begins: bool, room: int) -> str:
    """What a thread reads between two steps: each end once, all that came meanwhile together."""
    if not (here := threads.machine()):
        return ""
    if begins:
        from harness_core import handed_turns

        # If somebody else writes just now, what T3 has written down says that it works.
        with suppress(sqlite3.Error):
            handed_turns.begins(state, thread, now)
    # Nor does anything wait for what has just ended. It comes at the next step.
    with suppress(sqlite3.Error):
        settle(state, now, asks=False)
    if room <= len(HEAD) + 62:
        return ""
    found, mine = glimpse(state, here, now), (here, thread)
    if (
        here not in found.board.machines
        and found.jobs
        and who_hears.may_lead(found.board, mine)
    ):
        # A short command can finish before the first list of threads exists.
        who_hears.fresh(found.board)
    news, shown, ids = _step(found, mine, now, room)
    if not ids:
        return ""
    # A wake can itself start this step before the sender has noted the receipt.
    files.ensure_private_dir(store(state).parent, base=state)
    try:
        with files.exclusive_lock(store(state).parent / "tells.lock", timeout_s=0):
            # A concurrent send can have used the older IDs. Reuse the snapshot unless
            # the store changed while we were fitting the lines.
            if found.turns and (current := glimpse(state, here, now)) is not found:
                found = current
                news, shown, ids = _step(found, mine, now, room)
            if _received(state, found, now, ids, mine=mine):
                # A recovered count can turn several details into one inspection notice.
                news, shown, ids = _step(found, mine, now, room)
            ends = [
                one.ids[0]
                for one in news[:shown]
                if not one.waits and one.ids[0] in found.jobs
            ]
            substitutes = [
                key for key in ends if found.now(found.jobs[key].giver) != mine
            ]
            new = seen(state, ids, now, thread, HOOK_S, once=substitutes)
    except HarnessError as exc:
        if exc.code in ("state_lock_busy", "state_lock_reentrant"):
            return ""
        raise
    if not new:
        return ""
    said = [
        HEAD,
        *(f"- {one.text}" for one in news[:shown] if new.intersection(one.ids)),
    ]
    if more := len(news) - shown:
        said.append(f"{more} more: `harness handed`.")
    return "\n".join([*said, said_once.once(_ALL)])


_BEGINS: Final = f"{who_hears.OURS} What you handed out"
WAKES: Final = f"{_BEGINS} has come back:"


def _notice_token(keys: Collection[str]) -> str:
    return desk.key("notice", "\n".join(sorted(keys)))[:12]


def _received(
    state: Path,
    found: World,
    now: float,
    only: Collection[str] | None = None,
    *,
    mine: Address | None = None,
) -> bool:
    """Check the original recipient's inbox. Return whether an older view was confirmed."""
    from harness_core import kept_messages

    sending = [
        (marker, actor, at)
        for (marker, actor), at in found.received.items()
        if marker.startswith("sending:") and actor[0] == found.here
    ]
    if not sending:
        return False
    when = {key: job.when for key, job in found.jobs.items()}
    wanted = set(only) if only is not None else None
    evidence: set[str] = set()
    for turn in found.turns:
        key = turn.id
        if wanted is None or key in wanted or "notice:" + key in wanted:
            evidence.update(turn.legacy_keys())
            evidence.update((key, "notice:" + key))
    # A page is not the message. Recover the whole original count only
    # when these exact keys reproduce the token for one actor and attempt.
    groups: dict[tuple[Address, float, str], list[str]] = defaultdict(list)
    for marker, actor, at in sending:
        token, _, detail = marker.removeprefix("sending:").partition(":")
        if detail.startswith("notice:"):
            groups[actor, at, token].append(detail)
    complete = {
        group
        for group, keys in groups.items()
        if sum(not key.startswith("notice:check:") for key in keys) <= MOST
        and _notice_token(keys) == group[2]
    }
    whole = {group for group in complete if not evidence.isdisjoint(groups[group])}
    # A page of new failures may have no overlap at all. Check one
    # outstanding count for this reader, oldest first, even in that case.
    if mine and not whole:
        own = [group for group in complete if group[0] == mine]
        if own:
            whole.add(min(own, key=lambda group: (group[1], group[2])))
    # A single detail uses its own ID as token. Its provisional status
    # belongs to that exact send, never to a separate attempt or actor.
    for (actor, at, token), keys in groups.items():
        if (
            token in evidence
            and keys == [f"notice:check:ended:{token}"]
            and found.received.get(("sending:" + token, actor)) == at
        ):
            whole.add((actor, at, token))
    attempts: dict[str, list[tuple[str, str, str, float]]] = defaultdict(list)
    for marker, actor, at in sending:
        token, _, detail = marker.removeprefix("sending:").partition(":")
        key = detail or token
        if key in evidence or (actor, at, token) in whole:
            if found.has_read(key, actor):
                continue
        else:
            source = key.removeprefix("notice:")
            if (
                source not in when
                or found.told(key)
                or wanted is not None
                and key not in wanted
            ):
                continue
            at = when[source]
        attempts[actor[1]].append((token, key, marker, at))
    earlier: list[tuple[str, str, str]] = []
    # harness: allow-loop-io one indexed read per recipient with an interrupted send
    for thread, pending in attempts.items():
        messages = kept_messages.direct(
            found.here, thread, min(row[3] for row in pending) - desk.NEAR_S
        )
        ids = {
            key: at
            for at, text, _ in messages
            # A release from before had more words behind it.
            if text.startswith(_BEGINS)
            for key in re.findall(r"(?m)^\[handed:([a-f0-9]{12})\] ", text)
        }
        received, clear = list[str](), list[str]()
        for token, key, marker, at in pending:
            if token not in ids:
                continue
            if key in evidence or ((found.here, thread), at, token) in whole:
                if ids[token] >= at - desk.NEAR_S:
                    earlier.append((marker, thread, key))
            else:
                received.append(key)
                clear.append(marker)
        seen(state, received, now, thread, HOOK_S, clear=clear)
        for key in received:
            found.read[key].add((found.here, thread))
    found.history = None
    if not earlier:
        return False
    # Keep the first confirmed attempt's clock. A later run can arrive before recovery.
    batch = (json.dumps(earlier),)
    with writing(state, HOOK_S) as db:
        rows = db.execute(
            """INSERT OR IGNORE INTO handed_read
               SELECT m.value ->> 2, r.thread, r.at FROM json_each(?) m JOIN handed_read r
               ON r.id = m.value ->> 0 AND r.thread = m.value ->> 1
               ORDER BY r.at RETURNING id, thread, at""",
            batch,
        ).fetchall()
        db.execute(
            """DELETE FROM handed_read WHERE (id, thread) IN
               (SELECT value ->> 0, value ->> 1 FROM json_each(?))""",
            batch,
        )
    _reads(found, rows)
    return bool(rows)


def tells(state: Path, now: float) -> float:
    """Wake whoever rests on this machine and has something back. Returns after how many seconds somebody has to come again:
    T3 did not take it, they were woken just now and the next ends come together, or a thread works on another machine.
    0 if nobody waits. Of commands that are out `watch` knows itself."""
    if not (here := threads.machine()):
        return 0
    found = world(state, here, now)
    if missing := {BEGAN, OUTCOMES} - found.noted.keys():
        seen(state, missing, now)
    _keeps(state, found)
    _counts(state, found, now)
    leads, waits = _leads(found, now)
    if leads:
        # Two that tell at the same moment would each wake them.
        files.ensure_private_dir(store(state).parent, base=state)
        with files.exclusive_lock(store(state).parent / "tells.lock", timeout_s=0):
            # As it is now. The list can be a minute old, and whoever has just come to rest hears nothing between two steps.
            # A handover or a restored part can race the first selection too.
            found = world(state, here, now)
            if who_hears.fresh(found.board):
                _received(state, found, now)
                leads, waits = _leads(found, now)
                waits += _wake(state, found, leads, now)
            else:
                waits.append(AGAIN_S)
    return min(waits, default=0.0)


def _keeps(state: Path, found: World) -> None:
    """Note here how what was handed out has ended elsewhere. The other machine says it only of its newest ones, and after that
    the last word that it was asked for would count again, and that was "it runs"."""
    rows: list[tuple[str, str, float, float, str]] = []
    for one in found.out.values():
        job = found.jobs.get(one.id)
        if one.place and one.id not in found.kept and job and job.ended:
            said = {key: getattr(job, key) for key in _SAID}
            said["giver"] = "\t".join(job.giver)
            # With the time of its end, because nobody was asked now.
            rows.append((one.id, job.machine, job.when - job.ended, job.when, json.dumps(said)))  # fmt: skip
    if rows:
        with writing(state) as db:
            db.execute(
                """INSERT OR REPLACE INTO handed_home
                   SELECT value ->> 0, value ->> 1, value ->> 2, value ->> 3, value ->> 4 FROM json_each(?)""",
                (json.dumps(rows),),
            )


def _counts(state: Path, found: World, now: float) -> None:
    """Note once how long each command has taken that was given a name, so that it is known of the next one when it is late.
    Waiting for room is no work. No hook comes here."""
    new = {
        one.id: (one, job)
        for one in found.out.values()
        if one.folder
        and f"took:{one.id}" not in found.noted
        and (job := found.jobs.get(one.id))
        and job.ended
    }
    if not new:
        return
    from harness_core import radar, usual

    config = paths.resolve()
    with writing(state) as db:
        # Of two that come here at one moment one notes it. Rather one too few than one twice.
        add = "INSERT OR IGNORE INTO handed_read VALUES(?, '', ?)"
        # harness: allow-loop-io what has ended since the last look, a few at most
        mine = [id_ for id_ in new if db.execute(add, (f"took:{id_}", now)).rowcount]
    # harness: allow-loop-io the same few
    for one, job in (new[id_] for id_ in mine):
        took = job.ended - job.begun - job.waited
        actor = radar.current_actor({"T3CODE_THREAD_ID": one.thread})
        usual.took(config, Path(one.folder), actor, PART, one.name, took, finished=job.how == FINISHED)  # fmt: skip


def project(config: paths.HarnessPaths, folder: Path) -> Path:
    """The same for each worktree of a project. This one can be gone when the command has ended."""
    from harness_core import radar

    try:
        origin = radar.canonical_workspace(radar.resolve_workspace(folder))
        if origin == folder and folder != Path.cwd() and not radar.is_workspace(origin):
            # An export outside any project can be new for every run.
            # Its exact target still distinguishes the jobs in the recap.
            return radar.canonical_workspace(radar.resolve_workspace(Path.cwd()))
        return origin
    except HarnessError, OSError:
        return folder


def usually(config: paths.HarnessPaths, folder: Path, name: str) -> tuple[float, str]:
    """After how many seconds a command of this name is late, and why. 0 if nobody knows it. One in ten takes longer than
    nine of ten do, and that alone is no news."""
    from harness_core import usual

    if not (found := usual.usual(PART, name, workspace=folder, config=config)):
        return 0, ""
    return math.ceil(max(1.5 * found.most, found.most + 60) / 60) * 60.0, usual.words(found)  # fmt: skip


def _leads(found: World, now: float) -> tuple[list[Address], list[float]]:
    """Whoever is on this machine and may have something back, and after how many seconds there may be more."""
    from harness_core import handed_turns

    # As long as `watch` asks for it. After that it is in the list, and nobody comes back for it any more.
    leads = [found.giver(one) for one in found.out.values() if not one.over and not found.told(one.id) and one.begun + one.longest > now - OLD_S]  # fmt: skip
    waits: list[float] = []
    for job in found.jobs.values():
        if job.ended and not found.told(job.id) and now - job.when < OLD_S:
            lead = found.giver(job)
            leads.append(lead)
            if found.board.states.get(lead) == "failed":
                since = max(job.when, found.board.last.get(lead, 0))
                if since + who_hears.HOUR_S > now:
                    waits.append(since + who_hears.HOUR_S - now + 1)
    # All outcomes of one helper have the same route on each side of
    # the one-hour wait. Resolve it once per look, again after fresh().
    routes: dict[tuple[Address, Address | None, bool], who_hears.Hears | None] = {}
    eligible: set[Address] = set()
    for turn in found.turns:
        if (
            turn.held
            or handed_turns.backfill(found, turn, now)
            or max(turn.wrote, turn.ended) < now - OLD_S
        ):
            continue
        route = (
            turn.who,
            turn.launch,
            turn.complete and found.board.at - turn.ended >= who_hears.HOUR_S,
        )
        if route not in routes:
            routes[route] = found.hears(turn)
        if not (to := routes[route]) or not to.whom:
            continue
        mine = to.whom and to.whom[0] == found.here
        if turn.complete:
            if to.how != who_hears.LATER and (not mine or to.whom in eligible):
                continue
            if not handed_turns.proven(found, turn) or handed_turns.by_hand(
                turn, found
            ):
                continue
            if (
                handed_turns.explained(found, turn, to.whom)
                or found.has_read("notice:" + turn.id, to.whom)
                or handed_turns.heard(found, turn)
                or handed_turns.earlier_receipt(found, turn)
            ):
                continue
            if mine:
                eligible.add(to.whom)
            # Whoever leads it has stopped. If they don't go on, somebody above hears it then.
            if to.how == who_hears.LATER:
                since = max(turn.ended, found.board.last.get(to.whom, 0))
                waits.append(max(since + who_hears.HOUR_S - now, 0) + 1)
        elif mine and found.now(turn.who)[0] != found.here:
            # Its machine may not reach this one. A day after the last message nobody waits like that any more.
            leads.append(to.whom)
            waits.append(AGAIN_S)
    return sorted(eligible | {lead for lead in leads if lead[0] == found.here}), waits


def _wake(state: Path, found: World, leads: Collection[Address], now: float) -> list[float]:  # fmt: skip
    waits: list[float] = []
    declined: list[tuple[str, str]] = []
    # harness: allow-loop-io whoever rests and has something out, a few at most
    for lead in leads:
        if who_hears.reach(found.board, lead, returning=True).how != who_hears.WAKE:
            continue
        news, soon = _back(found, lead, now)
        returning = lead in found.board.done
        if returning:
            # No late notice, quiet turn or summary starts another task for a child.
            news = [
                line
                for line in news
                if not line.waits
                and (job := found.jobs.get(line.ids[0]))
                and job.ended
                and found.now(job.giver) == lead
                and now - job.when < OLD_S
            ]
        if soon:
            waits.append(soon + 1)
        if all(one.waits for one in news):
            continue
        if (wait := who_hears.woken(state, lead) + TOGETHER_S - now) > 0:
            waits.append(min(wait, TOGETHER_S) + 1)
            continue
        markers: list[str] = []
        lines: dict[str, str] = {}
        for one in news[:SHOWN]:
            token, prefix = one.ids[0], ""
            if not one.waits and token.startswith("notice:"):
                token = _notice_token(one.ids)
                markers.extend(f"sending:{token}:{key}" for key in one.ids)
                prefix = f"[handed:{token}] "
            elif not one.waits and ID.fullmatch(token):
                markers.append("sending:" + token)
                markers.extend(f"sending:{token}:{key}" for key in one.ids[1:])
                prefix = f"[handed:{token}] "
            lines[f"handed:{token}"] = prefix + one.text
        started = seen(state, markers, now, lead[1])
        sent = who_hears.wake(
            state,
            found.board,
            lead,
            lines,
            now,
            WAKES,
            returning=returning,
            check_reply=bool(markers),
        )
        if sent:
            seen(
                state,
                [id_ for one in news[:SHOWN] for id_ in one.ids],
                now,
                lead[1],
                clear=markers,
            )
            if len(news) > SHOWN:
                waits.append(TOGETHER_S + 1)
        else:
            if sent is False:
                # A refused retry says nothing about an earlier send whose reply was lost.
                declined.extend((marker, lead[1]) for marker in started)
            waits.append(AGAIN_S)
    # Interrupted and unanswered attempts need an inbox check at the next look.
    if declined:
        with writing(state) as db:
            db.execute(
                "DELETE FROM handed_read WHERE (id, thread) IN (SELECT value ->> 0, value ->> 1 FROM json_each(?))",
                (json.dumps(declined),),
            )
    return waits


def at_look(state: Path) -> None:
    """After every look and every visit of another machine. What goes wrong here is tried again at the next one."""
    with suppress(OSError, ValueError, LookupError, sqlite3.Error, HarnessError):
        now = time.time()
        try:
            soon = tells(state, now)
        except HarnessError as exc:
            if exc.code != "state_lock_busy":
                raise
            soon = TOGETHER_S  # Another one is just telling. Whatever it has not seen yet is told then.
        watch(state, now, soon)
        # Last, so that nobody waits for it. A machine where no command ever runs has a store as well.
        _tidy(state, now)
    with suppress(OSError, ValueError, LookupError, sqlite3.Error, HarnessError):
        from harness_core import kept_messages

        kept_messages.at_look(state, time.time())


def came() -> None:
    """Something has ended here, or it is time to ask again. Whoever handed it out hears it now, also on another machine."""
    config = paths.resolve()
    state, now = config.state, time.time()
    settle(state, now)
    fetch(config, now)
    at_look(state)
    if neighbours.switched_on() and neighbours.wants(state, str(Path.home()), now):
        from harness_core.neighbours_look import reader

        reader()


def _has_clock() -> bool:
    """Only the real home of a user gets one. A test with a home of its own would leave it behind in the manager of the real
    one, and it would go off when all that it belongs to is gone. A trial says that it wants one."""
    if os.environ.get("HARNESS_HANDED_CLOCK") == "1":
        return True
    with suppress(OSError, KeyError):
        return os.path.samefile(Path.home(), pwd.getpwuid(os.getuid()).pw_dir)
    return False


def _later(state: Path, seconds: float = 0) -> bool:
    """Let the service manager call `came`, now or after some time. Nothing of ours runs until then."""
    names = [f"--setenv={name}={value}" for name, value in _surroundings().items()]
    when = [f"--on-active={round(seconds)}"] if seconds else []
    when.append(f"--unit={_prefix(state)}tells-{token_hex(4)}")
    try:
        return not _systemd("systemd-run", "--user", "--quiet", "--collect", STAYS, *when, *names, "--", *_came()).returncode  # fmt: skip
    except Unknown:
        return False
    except No:
        # A Mac has no such manager. There a shell sleeps until then. It costs nothing, and is gone after a restart.
        if seconds:
            sleeps = ["/bin/sh", "-c", 'sleep "$1"; shift; exec "$@"', "handed"]
            subprocess.Popen(
                [*sleeps, str(round(seconds)), *_came()],
                **dict.fromkeys(("stdin", "stdout", "stderr"), subprocess.DEVNULL),
                cwd="/",
                start_new_session=True,
            )
        return bool(seconds)


def tell_soon(state: Path) -> None:
    """Tell it in the background. As a service of its own, because a script that says its end may be one that ends now, and
    would take along whatever it has started."""
    if not _later(state):
        migration_view.away("from harness_core.handed import came; came()")


def watch(state: Path, now: float, soon: float = 0) -> None:
    """As long as something is out, ask again after a while, or after `soon` seconds if somebody could not be told.

    A machine that can't reach this one waits to be visited, and at night nobody works here who would do that. This lies with
    whoever handed it out, so it also holds if the other machine is gone."""
    with reading(state) as db:
        if not db or not _has_clock():
            return
        ask = "SELECT 1 FROM handed_out WHERE over = 0 AND begun + longest > ? AND id NOT IN (SELECT id FROM handed_read) LIMIT 1"
        if not soon and not db.execute(ask, (now - OLD_S,)).fetchone():
            return
        due = now + (soon or AGAIN_S)
        if _set_already(db, now, due):
            return
    with writing(state) as db:
        # Of several that come here at one moment one sets it.
        if _set_already(db, now, due):
            return
        db.execute("INSERT OR REPLACE INTO handed_clock VALUES(1, ?)", (due,))
    if not _later(state, due - now):
        with writing(state) as db:
            db.execute("DELETE FROM handed_clock WHERE due = ?", (due,))


def _set_already(db: sqlite3.Connection, now: float, due: float) -> bool:
    row = db.execute("SELECT due FROM handed_clock").fetchone()
    return bool(row and now < row[0] <= due)


# ---- The list -----------------------------------------------------------------------------------------------------------


def stands(one: Out, found: World, now: float) -> str:
    """How something stands that has not come back. What nobody knows is never called running."""
    job, name = found.jobs.get(one.id), one.place or "this machine"
    for_ = since(max(0.0, now - one.begun))
    if not job and one.id in found.none:
        return f"it never began, or is long gone. {name} knows nothing of it"
    # Without a word on this very command only its start is known, however often the machine was heard since.
    heard = max(found.heard.get(job.machine, 0.0) if job else 0.0, one.sure)
    if not heard:
        return f"out for {for_}. Nobody knows whether it began"
    if now - heard > SILENT_S:
        return f"nobody knows. {name} was last heard {since(now - heard)} ago, and then it was running"  # fmt: skip
    lately = f" as of {since(now - heard)} ago" if now - heard >= FRESH_S else ""
    if job and job.waits:
        waits = since(max(0.0, now - one.begun - (job.waits - job.begun)))
        return f"has waited for room for {waits} and does not run yet{lately}: {job.why}"  # fmt: skip
    return f"running for {for_}{lately}"


def listed(state: Path, mine: Address, now: float) -> tuple[list[tuple[Out, str]], list[Job], World]:  # fmt: skip
    """What this thread has out, and what has come back to it, the newest first."""
    settle(state, now)
    found = world(state, mine[0], now)
    # A lead can still inspect a result they received after the helper goes on.
    back = [
        job
        for job in found.jobs.values()
        if job.ended and (found.giver(job) == mine or found.has_read(job.id, mine))
    ]
    back.sort(key=lambda job: -job.when)
    ids = {job.id for job in back}
    still = [one for one in found.out.values() if found.giver(one) == mine and one.id not in ids and not one.over and not found.told(one.id)]  # fmt: skip
    still.sort(key=lambda one: one.begun)
    return [(one, stands(one, found, now)) for one in still], back, found


def pick(
    state: Path, mine: Address, name: str, now: float, *, showing: bool = False
) -> tuple[str, str]:
    """The ID of something handed out and where it is, by its name or the beginning of its ID. The newest of a name."""
    _, back, found = listed(state, mine, now)
    fits = [
        one
        for one in found.out.values()
        if found.owner(one) == mine and (one.name == name or one.id.startswith(name))
    ]
    if showing and not fits:
        for job in back:
            if job.name == name or job.id.startswith(name):
                if job.id in found.out:
                    return job.id, found.out[job.id].place
                if job.machine == mine[0]:
                    return job.id, ""
                if place := found.names.get(job.machine):
                    return job.id, place
                raise No(
                    "handed_no_machine",
                    "The result is here, but this machine has no route to its output.",
                )
    if not fits:
        raise No("handed_unknown", f"You have handed out nothing called {name}. `harness handed` shows what there is.")  # fmt: skip
    one = max(fits, key=lambda one: one.begun)
    return one.id, one.place


def forget(state: Path, mine: Address, name: str, now: float) -> str:
    """Whoever handed it out does not wait for it any more. Nothing is stopped by that."""
    id_, _ = pick(state, mine, name, now)
    with writing(state) as db:
        db.execute("UPDATE handed_out SET over = ? WHERE id = ?", (now, id_))
        db.execute("INSERT OR IGNORE INTO handed_read VALUES(?, ?, ?)", (id_, mine[1], now))  # fmt: skip
    return id_


# ---- The hook -----------------------------------------------------------------------------------------------------------


def hook() -> None:
    """At the end of a turn (`harness handed hooks`). It never says anything: a word from a hook at this place would let the turn
    go on."""
    from harness_core import handed_turns, waiting

    event, state = sys.argv[2], Path(sys.argv[3]).parent
    payload: Row = {}
    with suppress(ValueError, RecursionError):
        said: object = json.load(sys.stdin.buffer)
        payload = cast(Row, said) if isinstance(said, dict) else {}
    me = os.environ.get("T3CODE_THREAD_ID", "")
    inside = waiting._helper(payload)  # pyright: ignore[reportPrivateUsage]
    if event in EVENTS and me and not inside and neighbours.switched_on():
        with suppress(OSError, ValueError, sqlite3.Error, HarnessError):
            handed_turns.at_end(event, payload, state, me, time.time())
    if sys.argv[4:] == ["acp"]:
        print("{}")
