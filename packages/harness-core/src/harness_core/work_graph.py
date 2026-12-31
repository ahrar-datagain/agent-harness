import re
import time
from bisect import bisect_left
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime
from itertools import batched, groupby
from pathlib import Path
from typing import Any, Final, NamedTuple, cast

from harness_core import (
    board,
    colophon_tickets,
    desk,
    files,
    goes_on,
    landing,
    neighbours,
    neighbours_list,
    older_git,
    own_changes,
    parity,
    paths,
    readings,
    running,
    task_names,
    threads,
    who_has,
    who_hears,
    words,
)
from harness_core import live as live_runs
from harness_core.errors import HarnessError
from harness_core.neighbours import Row, since
from harness_core.threads import Address

FORMAT: Final = 1
WAITS, BUILDING, READING, REPAIR = "waits", "building", "reading", "repair"
READY, GOING, STUCK = "ready", "going live", "stuck"
STATES: Final = (STUCK, REPAIR, READY, GOING, READING, WAITS, BUILDING)
ALIVE, QUIET, HANGS = "alive", "quiet", "stuck"
AFTER, NEEDS, SAME, PART = "after", "needs", "same files", "part of"
READER, VERDICT, LANDING, RUNNING = "reader", "verdict", "landing", "live"
ANSWER, PERSON, ACCOUNT = "answer", "person", "account"
STOPPED, ERROR, SILENCE, START = "stopped", "error", "silence", "start"
CAUSES: Final = {
    **{READER: "Nobody reads it yet", VERDICT: "The verdict is pending", NEEDS: "Another piece comes first"},
    **{LANDING: "Ready, and isn't on the main line yet", RUNNING: "On the main line, and doesn't run yet"},
    **{ANSWER: "It has asked whoever leads it", PERSON: "A question to the person", ACCOUNT: "Its account is empty"},
    **{STOPPED: "Somebody has stopped it", ERROR: "Its last turn ended with an error", SILENCE: "It rests, and nobody has said why"},
    START: "Its next turn hasn't begun",
}
THE_PERSON: Final = "the person"
_START_S: Final = 300
QUIET_S: Final = 600
OLD_S: Final = 43_200
HANDED_S: Final = 86_400
UNREAD_S: Final = 43_200
_STANDS, _ENOUGH, _DAYS, _COMMITS = 0.5, 10, 30, 40
_LINE: Final = 600
_BACK_S: Final = 14 * 86_400
_BACK_LOOK_S: Final = 1.5
_UNSEEN, _BACK = "unseen", "taken back"
LINES: Final = 60
_COMMIT: Final = re.compile(r"(?=[a-f]*\d)[0-9a-f]{7,40}")
_WORD: Final = 2
_LETTERS: Final = 90
_KEYS, _NAMED = 200, 40
_ASKS, _GROUPS, _TROUBLE = 8, 6, 5
_MOST: Final = 3


def _link(address: Address) -> str:
    return "t3-thread:" + f"//v2/{address[0]}/{address[1]}"


class Who(NamedTuple):
    address: Address
    title: str
    machine: str
    state: str
    last: float
    requested: float = 0
    stopped: float = 0

    @property
    def now(self) -> str:
        return f"its next turn was asked for at {desk.clock(self.requested)} and hasn't begun" if self.requested else ""

    @property
    def link(self) -> str:
        return _link(self.address)


class Held(NamedTuple):
    cause: str
    says: str
    since: float
    acts: str = ""
    link: str = ""
    does: str = ""


class Came(NamedTuple):
    line: float
    ran: float = 0

    @property
    def last(self) -> float:
        return max(self)


class _Reader(NamedTuple):
    who: Who
    model: str
    reads: str


@dataclass
class Unit:
    id: str
    name: str
    who: Who
    says: str = ""
    ticket: str = ""
    state: str = BUILDING
    since: float = 0
    round: int = 0
    next: str = ""
    by: str = ""
    why: str = ""
    lead: Address | None = None
    tip: str = ""
    now: bool = True
    rests: bool = False
    closed: bool = False
    needs: str = ""
    held: Held | None = None
    over: Sequence[Address] = ()
    parts: list[int] = field(default_factory=list[int])
    people: str = ""
    reader: _Reader | None = None
    public_says: str = ""
    public_name: str = ""
    original: str = ""
    questions: list[str] = field(default_factory=list[str])


class Link(NamedTuple):
    one: str
    other: str
    kind: str
    why: str = ""


class Wait(NamedTuple):
    id: str
    asks: str
    since: float
    link: str
    answers: Sequence[str] = ()


@dataclass
class Graph:
    project: str
    at: float
    units: list[Unit] = field(default_factory=list[Unit])
    links: list[Link] = field(default_factory=list[Link])
    waits: list[Wait] = field(default_factory=list[Wait])
    lead: Who | None = None
    live: list[tuple[str, float]] = field(default_factory=list[tuple[str, float]])
    before: list[tuple[str, float]] = field(default_factory=list[tuple[str, float]])
    unseen: list[tuple[str, float]] = field(default_factory=list[tuple[str, float]])
    back: list[tuple[str, float]] = field(default_factory=list[tuple[str, float]])
    unsure: str = ""
    repos: set[str] = field(default_factory=set[str])
    silent: list[Who] = field(default_factory=list[Who])
    people: dict[Address, tuple[Who, str]] = field(default_factory=dict[Address, tuple[Who, str]])
    names: Mapping[Address, str] = field(default_factory=dict[Address, str])
    old: list[str] = field(default_factory=list[str])
    trouble: list[str] = field(default_factory=list[str])
    titles: dict[str, str] = field(default_factory=dict[str, str])
    live_tips: dict[str, str] = field(default_factory=dict[str, str])
    subjects: dict[Address, str] = field(default_factory=dict[Address, str])
    activity: dict[Address, str] = field(default_factory=dict[Address, str])
    actors: set[Address] = field(default_factory=set[Address])
    machines: set[str] = field(default_factory=set[str])


class _Hand(NamedTuple):
    tip: str
    when: float
    began: float
    receipt: desk.Line | None = None
    disputed: Collection[str] = ()


class _Piece(NamedTuple):
    own: Sequence[str]
    files: set[str]
    handed: float


class _Picked(NamedTuple):
    last_patch: float
    seen: float


class _Reporting:
    def __init__(self, world: desk.World, repos: set[str], reads: readings.Known) -> None:
        self.world, self.repos = world, repos
        self.places = {who: set(places) for who, places in world.repos.items()}
        for who, (_, places) in world.origins.items():
            if not self.places.get(who):
                self.places[who] = set(places)
        self.current = {who for who in world.states if self._current(who)}
        self.unclear = set[Address]()
        self.appointed: dict[Address, desk.Assignment] = {}
        owners: dict[tuple[Address, float], tuple[Address, Address]] = {}
        for word in sorted(world.words, key=lambda one: one.when):
            writer = threads.follow(world.moves, word.writer)
            self.appointed[writer] = word
            pair = threads.follow(world.moves, word.lead), threads.follow(world.moves, word.previous)
            if owners.setdefault((writer, word.when), pair) != pair or word.when > world.at:
                self.unclear.add(writer)
        for when, old, new in world.heirs:
            source = threads.follow(world.moves, old)
            pair = threads.follow(world.moves, new), desk.NOBODY
            if owners.setdefault((source, when), pair) != pair or when > world.at:
                self.unclear.update((source, world.now(source)))
        desks = {(desk.PART, repo) for repo in repos}
        leads = {world.now(address) for address in desks}
        lead = next(iter(leads)) if len(leads) == 1 and desks.isdisjoint(self.unclear) else None
        self.lead = lead if lead in self.current and lead not in self.unclear else None
        subjects = who_hears.subjects(world, self.lead, repos & self.places[self.lead]) if self.lead else {}
        self.subjects = {who: name for who, name in subjects.items() if who in self.current and who not in self.unclear}
        self.known = reads
        self.disputed: dict[tuple[Address, str, float], set[str]] = {}
        sent: dict[tuple[Address, str, float], tuple[Address, str, str, str]] = {}
        for line in world.lines:
            if line.ready:
                event = threads.follow(world.moves, line.sender), line.unit, line.said
                receipt = threads.follow(world.moves, line.original or line.lead), line.tip, line.ticket, line.route
                first = sent.setdefault(event, receipt)
                if first != receipt:
                    self.disputed.setdefault(event, {first[1]}).add(line.tip)

        self.reads: dict[tuple[Address, str, str], readings.Reading] = {}
        self.conflicts = set[tuple[Address, str, str]]()
        decisions: dict[tuple[Address, str, str, float], str] = {}
        self.last: dict[Address, readings.Reading] = {}
        self.placed = set[Address]()
        self.reused = set[Address]()
        for read in sorted(reads.readings, key=lambda one: one.when):
            writer = threads.follow(world.moves, read.writer)
            if read.reader[0] and read.reader[1]:
                reader = threads.follow(world.moves, read.reader)
                if read.reader[1] == readings.OURS + read.id:
                    self.placed.add(reader)
                before = self.last.get(reader)
                if before and before != read and not self._continuation(before, read):
                    self.reused.add(reader)
                self.last[reader] = read
            key = writer, read.unit, read.tip
            previous = self.reads.get(key)
            if previous and previous != read and previous.when == read.when:
                self.conflicts.add(key)
            elif not previous or previous.when < read.when:
                self.conflicts.discard(key)
            if read.state in (readings.GO, readings.FIX) and decisions.setdefault((*key, read.handed), read.state) != read.state:
                self.conflicts.add(key)
            self.reads[key] = read

    def _continuation(self, before: readings.Reading, read: readings.Reading) -> bool:
        return (
            0 < before.when < before.ended <= read.when
            and who_hears.same(self.world, before.writer, read.writer)
            and (before.unit, before.repo) == (read.unit, read.repo)
            and self.world.now(before.lead) == self.world.now(read.lead)
            and not (before.ticket and read.ticket and before.ticket != read.ticket)
        )

    def _current(self, who: Address) -> bool:
        return (
            not self.repos.isdisjoint(self.places.get(who, ()))
            and who[0] not in self.world.unseen
            and (who[0] == self.world.here or who[0] in self.world.told)
            and who_hears._current(self.world, who)  # pyright: ignore[reportPrivateUsage]
            and who_hears.takes_work(self.world, who)
        )

    def over(self, unit: Unit) -> list[Address]:
        writer, world = unit.who.address, self.world
        if not self.lead or writer == self.lead or writer not in self.current or writer in self.unclear:
            return []
        if writer in self.subjects:
            return [self.lead]
        assigned = self.appointed.get(writer)
        parent = assigned.lead if assigned else who_hears.started_by(world, writer)
        if not parent or parent in self.unclear or world.now(parent) != who_hears.leads(world, writer):
            return []
        captain = who_hears.subject_captain(world, writer)
        places = self.places[writer]
        if not places <= self.repos or places.isdisjoint(self.places[self.lead]):
            return []
        if captain and captain in self.subjects and places & self.places[captain] & self.places[self.lead]:
            if unit.ticket and (owner := who_hears.for_ticket(world, self.lead, places, unit.ticket)) and owner != captain:
                return []
            return [captain, self.lead]
        return [self.lead] if who_hears.leads(world, writer) == self.lead else []

    def began(self, read: readings.Reading) -> float:
        machine = read.reader[0]
        shift = self.world.readings[machine][0] if machine != self.world.here and machine in self.world.readings else 0
        return read.began + shift if read.began else read.when

    def _ordered(self, read: readings.Reading) -> bool:
        end = read.ended or self.world.at
        start = self.began(read)
        if read.when <= start <= end:
            return True
        if read.reader[0] == read.writer[0] or not read.began or not read.handed <= start <= end:
            return False
        return 0 <= read.began - read.at <= end - read.when

    def direct(self, writer: Address, unit: str, tip: str, line: desk.Line | None) -> readings.Reading | None:
        world = self.world
        key = writer, unit, tip
        read = self.reads.get(key)
        if not read or key in self.conflicts or read.repo not in self.repos or read.repo not in (self.places.get(writer) or self.repos):
            return None
        if not 0 < read.when <= world.at or not self._ordered(read):
            return None
        if read.state == readings.OPEN and read.ended:
            return None
        if read.state in (readings.GO, readings.FIX) and not read.when <= read.ended <= world.at:
            return None
        if not line or not line.ready:
            return read
        if not (line.tip == tip and 0 < line.said == read.handed <= read.when and line.said <= line.when <= world.at):
            return None
        if (writer, unit, line.said) in self.disputed or world.dropped(line) or not who_hears.same(world, line.sender, writer) or line.unit != unit:
            return None
        if line.ticket and read.ticket and line.ticket != read.ticket:
            return None
        if (repo := desk.repo_of(world, line)) and repo != read.repo:
            return None
        lead = world.now(line.lead)
        original = line.original or line.lead
        orders = self.known.repositories.get((writer, tip))
        if orders and orders != {(unit, world.now(original), line.said, read.repo)}:
            return None
        if any(who in self.unclear for who in (writer, original, line.lead, lead)):
            return None
        if who_hears.whose(world, original, line.said) != world.now(original):
            return None
        if line.original:
            assignment = self.appointed.get(writer)
            if not assignment or assignment.when <= line.said or not who_hears.same(world, assignment.previous, original):
                return None
            if world.now(assignment.lead) != lead:
                return None
        if not who_hears.same(world, read.lead, original) and not who_hears.same(world, read.lead, line.lead):
            return None
        if any(read.repo not in self.places[who] for who in (original, lead) if self.places.get(who)):
            return None
        if read.reader[0] and read.reader[1]:
            reader = threads.follow(world.moves, read.reader)
            if read.state == readings.OPEN and (reader in self.reused or self.last.get(reader) != read):
                return None
            if any(read.repo not in self.places[who] for who in (reader, read.reader) if self.places.get(who)):
                return None
            if reader in (writer, self.lead, threads.follow(world.moves, original), lead, who_hears.leads(world, writer)):
                return None
        return read

    def reader(self, line: desk.Line | None, read: readings.Reading) -> Address | None:
        world = self.world
        machine, thread = read.reader
        if not line or not line.ready or not machine or not thread or read.state == readings.VOID or read.replacement == "invalid":
            return None
        writer = threads.follow(world.moves, line.sender)
        if self.direct(writer, line.unit, line.tip, line) != read:
            return None
        original = line.original or line.lead
        if any(read.repo not in self.places.get(who, ()) for who in (writer, original, world.now(line.lead))):
            return None
        reader = threads.follow(world.moves, read.reader)
        if reader in self.reused or self.last.get(reader) != read or reader in world.moving:
            return None
        if reader in self.subjects or reader in self.unclear or reader in self.appointed:
            return None
        starter = world.led.get(reader) or who_hears.started_by(world, reader)
        if starter and not any(who_hears.same(world, starter, source) for source in (writer, original, line.lead)):
            return None
        if reader not in self.placed and (not starter or thread.startswith(readings.OURS)):
            return None
        if read.state == readings.OPEN:
            if reader not in self.current or writer not in self.current:
                return None
            observed = who_hears._listed_at(world, reader)  # pyright: ignore[reportPrivateUsage]
            started = self.began(read)
            if observed < started or (read.began and world.began.get(reader, started) < started):
                return None
            if read.began and world.states[reader] not in (threads.RUNNING, "completed"):
                return None
            return reader
        if not read.began or reader != read.reader or world.began.get(reader, 0.0) > read.ended:
            return None
        if not self.places.get(reader) and (reader not in self.placed or reader in world.states and reader not in world.done):
            return None
        return reader if read.state in (readings.GO, readings.FIX) else None


class Look:
    def __init__(self, state: Path, world: desk.World, project: str, repos: Collection[str]) -> None:
        self.state, self.world, self.now = state, world, world.at
        self.project = project
        self.repos = {*repos} or {repo for who, title in world.projects.items() if title == project for repo in world.repos.get(who, ())}
        self.reads = readings.known(state, world, self.now)
        candidates = {who for who in world.projects if self._ours(who)}
        self.lands = min((x["since"] for x in landing.by_itself(state, self.repos).values()), default=float("inf"))
        self.tickets = {(machine, id_): one for machine, (_, said) in world.tickets.items() for id_, one in said.get("threads", {}).items()}
        self.rests = {(machine, id_): (shift, one) for machine, (shift, said) in world.tickets.items() for id_, one in said.get("rests", {}).items()}
        self.says: dict[tuple[Address, str], tuple[float, str]] = {}
        self.shown = {
            (threads.follow(world.moves, who), unit, tip): shown.people
            for (who, unit, tip), shown in board.for_people(state, world).items()
            if not board.unnoticed(shown.people)
        }
        self.hands: dict[tuple[Address, str], _Hand] = {}
        self.lines: dict[tuple[Address, str], desk.Line] = {}
        self.fixes: defaultdict[tuple[Address, str], set[str]] = defaultdict(set)
        self.asks: defaultdict[Address, dict[str, list[desk.Ask]]] = defaultdict(dict)
        some = {threads.follow(world.moves, one.writer) for one in self.reads.readings}
        some.update(threads.follow(world.moves, line.sender) for line in world.lines)
        self.closed = desk.closed(world, candidates | some)
        self.its = {who for who in candidates if who in world.projects and self._ours(who)}
        self.lead = self._lead()
        self.leading = {lead for who in self.its if (lead := who_hears.leads(world, who))}
        self.reporting = _Reporting(world, self.repos, self.reads)
        self._collect()
        self.submitted = self._submissions()
        self.by_writer: defaultdict[Address, dict[str, _Hand]] = defaultdict(dict)
        for (writer, name), hand in self.hands.items():
            self.by_writer[writer][name] = hand
        self.reports: defaultdict[Address, list[desk.Line]] = defaultdict(list)
        for key, line in self.lines.items():
            if line.ready or key not in self.hands or not world.dropped(line):
                self.reports[key[0]].append(line)
        self.builds = {who for who, _ in self.hands}
        self.names = task_names.names(world, (who for who in self.its if not self._only_reads(who)))
        self.files = _files(state)
        self.holds = {
            threads.follow(world.moves, who) for (id_, _), by in (self.files.changes if self.files else {}).items() if id_ in self.repos for who in by
        }
        self.above: dict[str, list[str]] = {}
        self.own: dict[str, tuple[str, Path, list[str]]] = {}
        self.bare: set[str] = set()
        self.missing: set[str] = set()
        self.unconfirmed: dict[tuple[Address, str], str] = {}
        self.read_in: defaultdict[tuple[Address, str], set[str]] = defaultdict(set)
        for reading in self.reads.readings:
            if reading.repo in self.repos:
                self.read_in[world.now(reading.lead), reading.unit].add(reading.repo)
        self.old: list[str] = []
        self.keys = world.keys
        self.landed: set[str] = set()
        self.goes: set[str] = set()
        self.unseen: set[str] = set()
        self.recorded: dict[tuple[Address, str], Came] = {}
        self.released: dict[tuple[Address, str], float] = {}
        self.came: dict[str, Came] = {}
        self.back: set[str] = set()
        self.checking: set[str] = set()
        self.went_in: set[str] = set()
        self._git()

    def _ours(self, who: Address) -> bool:
        theirs = {*self.world.repos.get(who, ())}
        if self.repos and theirs:
            return not self.repos.isdisjoint(theirs)
        return bool(self.project) and self.world.projects.get(who) == self.project

    def _lead(self) -> Address | None:
        world = self.world
        for repo in sorted(self.repos):
            if (who := world.now((desk.PART, repo)))[0] != desk.PART:
                return who
        gave = Counter(lead for who in self.its if (lead := who_hears.leads(world, who)) in self.its)
        return next((who for who, _ in gave.most_common()), None)

    def how(self, address: Address) -> str:
        return self.closed[address] if address in self.closed else desk.state_of(self.world, address)

    def _queued(self, address: Address) -> float:
        world, view = self.world, self.files
        if (
            not view
            or address not in view.waits
            or address in world.queue_held
            or address in world.done
            or address in world.moves
            or address[0] in world.unseen
        ):
            return 0
        count, requested, idle, left = view.waits[address]
        turn = view.people.get(address)
        if not count or not idle or left or not turn or turn["state"] != "completed" or turn["finished"] or not turn.get("ended"):
            return 0
        when = world.told.get(address[0], ("", 0.0))[1]
        if not 0 <= self.now - when <= neighbours.SILENT_S or not who_hears._recent(world, address):  # pyright: ignore[reportPrivateUsage]
            return 0
        shift, _ = world.readings.get(address[0], (0.0, {}))
        began = world.began.get(address, 0)
        if not began or turn["began"] + shift != began or turn["last"] != world.last.get(address):
            return 0
        offset, rest = self.rests.get(address, (0.0, None))
        if rest and (rest["at"] or rest["until"] and rest["until"] + offset > self.now):
            return 0
        return requested if began <= turn["ended"] + shift <= requested <= when else 0

    def who(self, address: Address) -> Who:
        world = self.world
        title, seen = world.titles.get(address, ("", 0.0))
        state, last = self.how(address), max(world.last.get(address, 0.0), seen)
        since = world.asked.get(address) or world.began.get(address) or last
        requested = since if state in threads.REQUESTED else self._queued(address) if state == "completed" else 0
        shift, rest = self.rests.get(address, (0.0, None))
        interrupted = state in threads.BY_HAND or bool(state in desk.ENDED and rest and rest["at"])
        stopped = 0.0
        if interrupted and rest and rest["at"]:
            if rest["by"] == threads.PERSON or neighbours.address(rest["by"])[1]:
                stopped = rest["at"] + shift
        hangs = state == "failed" or interrupted and not stopped
        how = HANGS if hangs else ALIVE if state == threads.RUNNING else QUIET
        if not last:
            last = max((line.when for line in self.reports[address]), default=0.0)
        return Who(
            address,
            title,
            world.told.get(address[0], ("", 0.0))[0],
            how,
            last,
            requested,
            stopped,
        )

    def _collect(self) -> None:
        world = self.world
        for line in sorted(world.lines, key=lambda one: one.said):
            if line.note or line.sender[1].startswith(desk.NOTICED):
                continue
            who = threads.follow(world.moves, line.sender)
            read = self.reporting.reads.get((who, line.unit, line.tip))
            if not self._works_here(who, line.lead, read.repo if read else ""):
                continue
            key = who, line.unit
            if line.ready and (tips := self.reporting.disputed.get((*key, line.said))):
                self.lines.pop(key, None)
                common = next(iter(tips)) if len(tips) == 1 else ""
                self.hands[key] = _Hand(common, line.said, line.said, disputed=tips)
                continue
            self.lines[key] = line
            if line.ready and line.tip:
                self._hand(key, line.tip, line.when, line)
        for one in self.reads.readings:
            if self.repos and one.repo and one.repo not in self.repos:
                continue
            who = threads.follow(world.moves, one.writer)
            if not self._works_here(who, one.lead, one.repo):
                continue
            key = who, one.unit
            if one.state == readings.FIX:
                self.fixes[key].add(one.tip)
            self._hand(key, one.tip, one.when)
        boards = world.boards
        local = world.told.get(world.here, ("", 0.0))[1]
        if world.here not in boards or any(line.sender[0] == world.here and line.said > local for line in self.lines.values()):
            boards = {**boards, world.here: (0.0, board.everywhere(paths.resolve(state_dir=str(self.state))))}
        for machine, (shift, said) in boards.items():
            for row in said.get("said", ()):
                key = threads.follow(world.moves, (machine, row["thread"])), row["unit"]
                when, text = row["at"] + shift, row["text"]
                last, previous = self.says.get(key, (0.0, ""))
                if when > last:
                    self.says[key] = when, text
                elif when == last and previous != text:
                    self.says[key] = when, ""
        for ask in world.asks:
            if world.open(ask) and ask.kind != desk.WENT:
                self.asks[threads.follow(world.moves, ask.sender)].setdefault(ask.unit, []).append(ask)

    def _hand(self, key: tuple[Address, str], tip: str, when: float, receipt: desk.Line | None = None) -> None:
        last = self.hands.get(key)
        if last and not receipt and (last.receipt or last.disputed):
            if last.tip == tip and when < last.began:
                self.hands[key] = last._replace(began=when)
            return
        if last and last.tip == tip:
            self.hands[key] = _Hand(tip, max(last.when, when), min(last.began, when), receipt)
        elif receipt or not last or last.when < when:
            self.hands[key] = _Hand(tip, when, when, receipt)
        elif last.when == when:
            self.hands[key] = _Hand("", when, when)

    def _works_here(self, who: Address, lead: Address, repo: str = "") -> bool:
        if who in self.its:
            return True
        if who in self.world.projects:
            return False
        return repo in self.repos if repo else self.world.now(lead) in {self.lead, *self.its}

    def _git(self) -> None:
        hands = {key: hand for key, hand in self.hands.items() if hand.tip and self._recent(hand)}
        tips = {hand.tip for hand in hands.values()} | {line.tip for key, line in self.lines.items() if line.tip and key[0] in self.its}
        self.missing = {hand.tip for hand in hands.values()}
        every = running.All(self.state)
        for repo in sorted(self.repos):
            with suppress(HarnessError, OSError, ValueError):
                if not (runs := every.of(repo)) or not runs.line:
                    continue
                names = sorted(tips)
                full = dict(zip(names, who_has.commits_of(runs.repo, names), strict=True))
                there = {one for one in full.values() if one}
                self.missing -= {name for name, one in full.items() if one}
                was = _tips(runs.repo, runs.ref)
                self.bare |= {hand.tip for hand in hands.values() if was.get(full[hand.tip], hand.when) < hand.when}
                above = parity.outside(runs.repo, there, [runs.line]) if there else {}
                self.above |= above
                later = self._later(hands, full)
                own = self._own(there & above.keys())
                self.own |= {name: (repo, runs.repo, own[one]) for name, one in full.items() if one in own}
                waits = parity.outside(runs.repo, there, [runs.tip]) if runs.sees and runs.tip and runs.tip != runs.line else {}
                merges = {part: parents for part, parents in above.items() if len(parents) > 1}
                pairs = set[tuple[str, str]]()
                for one, parts in own.items():
                    targets = {runs.line, *later.get(one, ())}
                    if one in waits:
                        targets.add(runs.tip)
                    pairs.update((part, new) for part in parts if part not in merges for new in targets)
                has = self._asks_git(runs.repo, runs.line, pairs)
                candidates: dict[str, list[str]] = {}
                for name, one in full.items():
                    if one and (one not in above or _stands(has, own[one], runs.line, merges)):
                        self.landed.add(name)
                        candidates[name] = own.get(one) or [one]
                        if runs.sees and not runs.tip:
                            self.unseen.add(name)
                        if one in waits and (one not in above or not _stands(has, own[one], runs.tip, merges)):
                            self.goes.add(name)
                    elif any(_stands(has, own.get(one, ()), new, merges) for new in later.get(one, ())):
                        self.went_in.add(name)
                partial = {name: own[one] for name, one in full.items() if name not in candidates and one in own and _enough(has, own[one], runs.line)}
                if partial and runs.tip and running.took_out(runs, ""):
                    candidates.update(partial)
                receipts: dict[tuple[Address, str], desk.Line] = {}
                if partial and runs.sees:
                    surviving = {name for name, parts in partial.items() if len(parts) > 1 and has.get((parts[0], runs.line), (0, 0))[0]}
                    receipts = self._receipts(repo, surviving) if surviving else {}
                handed = {hand.tip: hand.began for hand in self.hands.values() if hand.tip in candidates and self.now - hand.when < _BACK_S}
                for line in receipts.values():
                    candidates[line.tip] = partial[line.tip]
                    handed[line.tip] = min(line.when, handed.get(line.tip, line.when))
                if runs.tip:
                    self.checking.update(handed)
                its = older_git.files_of(runs.repo, {part for name in handed for part in candidates[name]})
                pieces = {
                    name: _Piece(candidates[name], {path for part in candidates[name] for path in its.get(part, ())}, when) for name, when in handed.items()
                }
                back = self._taken(runs, pieces, above if runs.tip == runs.line else waits)
                self.back |= back
                recorded = {line.tip for line in receipts.values()}
                dated = {name: one for name, one in pieces.items() if name not in partial or name in back or name in recorded}
                picks = {line.tip for line in receipts.values() if not self.world.mark(line.key).said}
                came, proven = self._came(runs, was, dated, merges, recorded, picks)
                self.came |= {name: when for name, when in came.items() if name not in recorded}
                for key, line in receipts.items():
                    mark = self.world.mark(line.key)
                    if not (when := came.get(line.tip)) or when.line < line.when:
                        continue
                    if mark.said == desk.LANDED:
                        if when.line > mark.first:
                            continue
                        seen = when.line
                    elif (pick := proven.get(line.tip)) and pick.last_patch >= line.when:
                        seen = pick.seen
                    else:
                        continue
                    if not runs.tip:
                        self.recorded[key] = Came(seen)
                    elif when.line <= when.ran <= self.now:
                        self.recorded[key] = when
                self._release_times(repo, runs, full)

    def _submissions(self) -> dict[str, dict[tuple[Address, str], desk.Line]]:
        found: defaultdict[str, dict[tuple[Address, str], desk.Line]] = defaultdict(dict)
        counts = Counter((line.key, line.at) for line in self.world.lines if line.ready)
        for key, line in self.lines.items():
            if not line.ready or counts[line.key, line.at] != 1:
                continue
            hand = self.hands.get(key)
            if not hand or hand.tip != line.tip or hand.when != line.when:
                continue
            known = desk.repo_of(self.world, line)
            places = {known} if known else set(self.world.repos.get(key[0], ()))
            if len(places) == 1:
                found[next(iter(places))][key] = line
        return found

    def _release_times(self, repo: str, runs: running.Runs, full: Mapping[str, str]) -> None:
        if not runs.sees or not runs.tip or runs.back:
            return
        hands = {
            key: line
            for key, line in self.submitted.get(repo, {}).items()
            if older_git.COMMIT.fullmatch(line.tip)
            and 0 < line.when
            and line.said <= line.when
            and not self.world.dropped(line)
            and (key[0], line.unit, line.said) not in self.reporting.disputed
        }
        if not hands:
            return
        first = _first_release(runs, min(line.when for line in hands.values()), self.now)
        for key, line in hands.items():
            tip = full.get(line.tip, line.tip)
            if tip not in first:
                continue
            _, at = first[tip]
            mark = self.world.mark(line.key)
            if mark.said == desk.BACK or mark.said == desk.LIVE and (mark.over != line.at or at > mark.seen or at > mark.first):
                continue
            if line.when <= at:
                self.released[key] = at

    def _receipts(self, repo: str, surviving: set[str]) -> dict[tuple[Address, str], desk.Line]:
        found: dict[tuple[Address, str], desk.Line] = {}
        for key, line in self.submitted.get(repo, {}).items():
            if line.tip not in surviving or self.now - line.when >= _BACK_S:
                continue
            mark = self.world.mark(line.key)
            if mark.over != line.at:
                continue
            if mark.said != desk.LANDED:
                read = self.reads.of(line.tip, line.sender)
                if mark.said or not read or read.state != readings.GO or read.ended != line.when:
                    continue
                if (read.repo, read.unit, read.lead) != (repo, line.unit, line.lead):
                    continue
            found[key] = line
        return found

    def _came(
        self, runs: running.Runs, was: Mapping[str, float], pieces: Mapping[str, _Piece], merges: Mapping[str, list[str]], recorded: set[str], picks: set[str]
    ) -> tuple[dict[str, Came], dict[str, _Picked]]:
        proven: dict[str, _Picked] = {}
        if not pieces:
            return {}, proven
        rows = older_git.line_of(runs.repo, runs.line, _LINE)
        at = {commit: n for n, (commit, *_) in enumerate(rows)}
        moves = [(at[tip], when) for tip, when in was.items() if tip in at]
        ran = [(at[tip], when) for tip, when in runs.versions if tip in at]
        changes = {
            name: [n for n, (_, when, paths_) in enumerate(rows) if when >= one.handed and not paths_.isdisjoint(one.files)]
            for name, one in pieces.items()
            if len(one.own) > 1
        }
        pairs = {(part, rows[n][0]) for name, indices in changes.items() for part in pieces[name].own if part not in merges for n in indices}
        has = self._asks_git(runs.repo, runs.line, pairs) if pairs else {}
        reverted, reversals = older_git.taken_back(runs.repo, runs.line, self.now) if recorded else (set[str](), set[str]())
        found: dict[str, Came] = {}
        picked: dict[str, int] = {}
        for name, one in pieces.items():
            present: Collection[int]
            if name in changes:
                versions = set[int]()
                end = 0
                complete = name in recorded
                for n in changes[name]:
                    if _stands(has, one.own, rows[n][0], merges, complete=complete):
                        versions.update(range(end, n + 1))
                    end = n + 1
                if not versions:
                    continue
                present = versions
                n = max(versions)
                if name in recorded and (
                    rows[n][1] > self.now
                    or not reverted.isdisjoint(one.own)
                    or rows[n][0] in reverted
                    or any(rows[i][0] in reversals for i in changes[name] if i < n)
                ):
                    continue
            else:
                after = [(len(one.files & paths_), n) for n, (commit, when, paths_) in enumerate(rows) if commit in one.own or when >= one.handed]
                most = max(after, default=(0, 0))[0]
                if not most:
                    continue
                n = max(n for count_, n in after if 2 * count_ >= min(len(one.files), 2 * most))
                present = range(n + 1)
            there = min((when for tip, when in moves if tip in present), default=rows[n][1])
            release = min((when for tip, when in ran if tip in present), default=0.0)
            if name in recorded and runs.tip:
                if at.get(runs.tip, _LINE) > n or release < rows[n][1]:
                    continue
                if there > release:
                    there = rows[n][1]
            if name in picks:
                picked[name] = n
            found[name] = Came(max(there, one.handed), release)
        if not picked:
            return found, proven
        parts = {part for name in picked for part in pieces[name].own}
        try:
            matches = older_git.publication(runs.repo, rows[min(picked.values())][0], parts)
        except HarnessError, OSError, ValueError:
            return found, proven
        published = {part: at[commit] for part, commit in matches.items() if commit in at and commit not in reverted}
        sightings = [(i, when) for i, when in moves if rows[i][1] <= when <= self.now] if not runs.tip else []
        for name, n in picked.items():
            positions = {published.get(part, -1) for part in pieces[name].own}
            last = min(positions)
            introduced = rows[n][1]
            if len(positions) != len(pieces[name].own) or last < n or rows[last][1] > introduced:
                continue
            seen = min((when for i, when in sightings if i <= n and when >= introduced), default=introduced)
            proven[name] = _Picked(rows[last][1], seen)
        return found, proven

    def _taken(self, runs: running.Runs, pieces: Mapping[str, _Piece], outside: Collection[str]) -> set[str]:
        if not runs.tip or not pieces:
            return set()
        file = self.state / "graph" / "back.json"
        try:
            kept: Row = cast(Row, files.read_state(file)).get(str(runs.repo), {})
            version, said = str(kept.get("version", "")), cast(dict[str, bool], kept.get("said", {}))
        except HarnessError, AttributeError:
            version, said = "", dict[str, bool]()
        reverted, _ = running._back(runs.repo, runs.tip)  # pyright: ignore[reportPrivateUsage]
        now = {one.own[0]: one.own[0] in reverted for one in pieces.values() if one.own[0] not in outside}
        indirect = (one for one in pieces.values() if one.own[0] in outside)
        until = time.monotonic() + _BACK_LOOK_S
        for one in sorted(indirect, key=lambda one: -one.handed):
            commit = one.own[0]
            was = said.get(commit)
            if was is None:
                touched = any(running.took_out(runs, path) for path in one.files)
                if touched and time.monotonic() > until:
                    continue
                now[commit] = touched and running.taken_back(runs.repo, commit, runs.tip)
            elif version == runs.tip:
                now[commit] = was
            else:
                now[commit] = running.taken_back(runs.repo, commit, runs.tip, "" if was else version)
        self.checking.difference_update(name for name, one in pieces.items() if one.own[0] in now)
        if now != said or version != runs.tip:

            def keep(before: Any) -> Any:
                return {**cast(Row, before or {}), str(runs.repo): {"version": runs.tip, "said": now}}

            with suppress(HarnessError, OSError):
                files.ensure_private_dir(file.parent, base=self.state)
                files.update_state(file, keep)
        return {name for name, one in pieces.items() if now.get(one.own[0])}

    def _asks_git(self, repo: Path, line: str, pairs: Collection[tuple[str, str]]) -> dict[tuple[str, str], tuple[int, int]]:
        file, name = self.state / "graph" / "stands.json", f"{line} {older_git.COUNTS}"
        try:
            known: Row = cast(Row, files.read_state(file)).get(name, {})
        except HarnessError, AttributeError:
            known = {}
        new = [(one, other) for one, other in pairs if f"{one} {other}" not in known]
        if new:
            out = older_git.deleted(repo, line, _DAYS)
            has = older_git.stands_there(repo, new, without=out)
            known |= {f"{one} {other}": [*has.get((one, other), (0, 0))] for one, other in new}

            def keep(before: Any) -> Any:
                kept = cast(dict[str, Row], before or {})
                last = {one: row for one, row in kept.items() if row.get("repo") != str(repo)}
                return {**last, name: {**known, "repo": str(repo)}}

            with suppress(HarnessError, OSError):
                files.ensure_private_dir(file.parent, base=self.state)
                files.update_state(file, keep)
        return {(one, other): (known[f"{one} {other}"][0], known[f"{one} {other}"][1]) for one, other in pairs}

    def _later(self, hands: Mapping[tuple[Address, str], _Hand], full: Mapping[str, str]) -> dict[str, set[str]]:
        its: defaultdict[Address, list[_Hand]] = defaultdict(list)
        for (who, _), hand in sorted(hands.items(), key=lambda one: one[1].when):
            if full[hand.tip]:
                its[who].append(hand)
        return {full[one.tip]: {full[new.tip] for new in some[n + 1 :]} - {full[one.tip]} for some in its.values() for n, one in enumerate(some)}

    def _own(self, tips: Collection[str]) -> dict[str, list[str]]:
        under = {tip: {tip, *self._below(tip)} for tip in tips}
        by: defaultdict[str, set[str]] = defaultdict(set)
        for tip, commits in under.items():
            for commit in commits:
                by[commit].add(tip)
        order = {commit: n for n, commit in enumerate(self.above)}
        found: dict[str, list[str]] = {}
        for tip, commits in under.items():
            found[tip] = sorted((one for one in commits if by[one] <= by[tip]), key=lambda one: order.get(one, -1))[:_COMMITS]
        return found

    def _recent(self, hand: _Hand) -> bool:
        return self.now - hand.when < HANDED_S

    def units(self) -> list[Unit]:
        found: list[Unit] = []
        for who in sorted(self.its | {who for who, _ in self.hands}):
            if who == self.lead:
                continue
            if self._only_reads(who):
                continue
            found += self._of(who)
        return found

    def _only_reads(self, who: Address) -> bool:
        its = self.tickets.get(who)
        builds = who in self.builds or bool(its and its["steps"] and not its["helps"])
        return not builds and goes_on.reads(self.world.titles.get(who, ("", 0))[0])

    def sentence(self, key: tuple[Address, str]) -> str:
        return self.shown.get((*key, self.hands[key].tip[: board.SHORT]), "")

    def finished(self, key: tuple[Address, str]) -> tuple[float, str]:
        line, hand = self.lines.get(key), self.hands[key]
        mark = self.world.mark(line.key) if line else None
        taken = bool(line and mark and mark.over >= line.at)
        came = self.came.get(hand.tip, Came(hand.when)).last
        if hand.tip in self.back:
            return came, _BACK
        status = _UNSEEN if hand.tip in self.checking else desk.LIVE
        if mark and taken and mark.said == desk.LIVE:
            return self.released.get(key, mark.first or mark.over), status
        if recorded := self.recorded.get(key):
            return (recorded.ran, status) if recorded.ran else (recorded.line, _UNSEEN)
        if self._goes(key):
            return 0.0, ""
        if hand.tip in self.landed and not (hand.tip in self.bare and line and line.ready):
            return (came, _UNSEEN) if hand.tip in self.unseen else (self.released.get(key, came), status)
        if line and line.ready:
            return self.world.dealt(line), ""
        writer, unit = key
        stopped = self.world.halted.get((self.world.now(writer), unit), 0.0)
        return stopped if stopped >= hand.when else 0.0, ""

    def _goes(self, key: tuple[Address, str]) -> bool:
        line, hand = self.lines.get(key), self.hands[key]
        mark = self.world.mark(line.key) if line else None
        said = bool(line and mark and mark.over >= line.at and mark.said == desk.LANDED)
        return hand.tip in self.goes or said and hand.tip not in self.landed

    def _of(self, address: Address) -> list[Unit]:
        who = self.who(address)
        open_ = address in self.world.states and address not in self.world.done
        name = self.names.get(address, "")
        mine = self.by_writer[address]
        left = {unit: hand for unit, hand in mine.items() if hand.tip not in self.went_in and not self.finished((address, unit))[0]}
        waiting = {unit: hand for unit, hand in left.items() if self._open((address, unit), hand, who)}
        self.old += [unit for unit, hand in left.items() if unit not in waiting and self.now - hand.when < desk.KEPT_S]
        found: list[Unit] = []
        taken = set[str]()
        shown = set[str]()
        submitted = {hand.tip for hand in waiting.values() if hand.receipt}
        submitted.update(tip for hand in waiting.values() for tip in hand.disputed)
        for unit, hand in sorted(waiting.items(), key=lambda one: -one[1].when):
            if not (hand.receipt or hand.disputed) and hand.tip in submitted:
                continue
            if not hand.tip or hand.tip not in taken:
                taken.add(hand.tip)
                taken.update(self._below(hand.tip) - self.goes)
                shown.add(unit)
                found.append(self._handed(who, unit, hand, open_))
        if not open_:
            return found
        lines = (line for line in self.reports[address] if line.unit not in waiting)
        line = max(lines, key=lambda one: one.when, default=None)
        handed = max((hand.when for hand in mine.values()), default=0.0)
        began = max(self.world.began.get(address, 0.0), who.requested, who.last - QUIET_S)
        state = self.how(address)
        works = state in desk.WORKS or state == "queued" or bool(who.requested)
        titled = desk.unit_of(who.title)
        report = line if line and line.when > handed and line.when >= who.requested else None
        current = report.unit if report else titled or name
        untitled = not titled and (not report or report.unit == report.sender[1])
        if report and report.unit not in (name, titled) and address not in self.leading:
            name = report.unit if not threads.TICKET.fullmatch(report.unit) else name
        active = not any(one.state in (REPAIR, STUCK) for one in found) and (not mine or report is not None or works and began > handed)
        asks: list[desk.Ask] = []
        for unit, some in self.asks.get(address, {}).items():
            if unit in shown:
                continue
            from_sender = all(ask.sender[1] == unit for ask in some)
            if active and (unit == current or untitled and from_sender):
                asks.extend(some)
                continue
            if previous := [ask for ask in some if ask.kind == desk.WORD]:
                other = Unit(
                    id=desk.key(address[1], "\nquestion " + unit),
                    name="Task" if from_sender else task_names.plain(unit) or name,
                    original=unit,
                    who=who._replace(requested=0),
                    now=False,
                    state=WAITS,
                    lead=who_hears.leads(self.world, address),
                )
                found.append(self._asked(other, previous))
            asks.extend(ask for ask in some if ask.kind != desk.WORD)
        if not active or not works and not self._speaks(line, address, bool(mine), asks):
            return found
        if current not in waiting:
            work = self._works(who, name, report, asks)
            work.original = current
            if any(one.id == work.id for one in found):
                work.id = desk.key(address[1], current)
            found.insert(0, work)
        return found

    def _speaks(self, line: desk.Line | None, address: Address, handed: bool, asks: Sequence[desk.Ask]) -> bool:
        its = self.tickets.get(address)
        steps = its["steps"] if its and not its["helps"] else ()
        if asks or line and not self.world.dealt(line) and not self.world.read(line):
            return True
        if any(not done for _, done in steps) or address in self.holds and not handed:
            return True
        return not line and not handed and self.now - self.world.last.get(address, 0.0) < OLD_S

    def _open(self, key: tuple[Address, str], hand: _Hand, who: Who) -> bool:
        read, age = self.reporting.reads.get((*key, hand.tip)), self.now - hand.when
        said = bool(read) and read.state != readings.VOID
        return age < (HANDED_S if said or who.state == ALIVE else UNREAD_S)

    def _below(self, tip: str) -> set[str]:
        found, todo = set[str](), [tip]
        while todo:
            for parent in self.above.get(todo.pop(), ()):
                if parent in self.above and parent not in found:
                    found.add(parent)
                    todo.append(parent)
        return found

    def named(self, address: Address, unit: str, from_sender: bool) -> tuple[str, str]:
        title = self.world.titles.get(address, ("", 0.0))[0]
        its = self.tickets.get(address)
        own, titled = (next((one for one in threads.TICKET.findall(text) if one.rpartition("-")[0] in self.keys), "") for text in (unit, title))
        name = self.names.get(address, "")
        if from_sender:
            name = name if name and not desk.unit_of(title) else "Task"
        elif name != unit and unit.casefold() not in desk.ROLES and not threads.TICKET.fullmatch(unit) and not _COMMIT.fullmatch(unit):
            name = ""
        return name or task_names.plain(unit), own or (its["ticket"] if its else "") or titled

    def _unit(self, who: Who, name: str, line: desk.Line | None) -> Unit:
        lead = who_hears.leads(self.world, who.address) or (self.world.now(line.lead) if line else None)
        hand = self.hands.get((who.address, name))
        source = hand.receipt if hand and hand.receipt else line
        from_sender = (source is not None and source.unit == name == source.sender[1]) or any(
            ask.sender[1] == name for ask in self.asks.get(who.address, {}).get(name, ())
        )
        called, ticket = self.named(who.address, name, from_sender)
        said = self.says.get((who.address, name), (0.0, ""))[1]
        public_name = ""
        if line and name == line.unit and name not in (who.title, desk.unit_of(who.title)):
            public_name = "" if from_sender else task_names.plain(name)
        elif who.title.partition(" · ")[0].casefold() in desk.ROLES:
            public_name = task_names.plain(desk.unit_of(who.title))
        return Unit(
            id=desk.key(who.address[1], "" if name == self.names.get(who.address) else name),
            name=called,
            original=name,
            who=who,
            says=said or task_names.does(who.title),
            public_says=self._activity(who.address, line) if line and name == line.unit else "",
            public_name=public_name,
            ticket=ticket,
            lead=lead,
            tip=line.tip if line else "",
        )

    def called(self, address: Address | None) -> str:
        if not address or not address[1]:
            return THE_PERSON
        return "its lead" if address == self.lead else self.names.get(address, "its lead")

    def _hears(self, one: Unit, lead: Address | None = None) -> Address | None:
        lead = lead if lead and lead[1] else one.lead or self.lead
        return who_hears.hears(self.world, lead, x=one.who.address).whom if lead else None

    def _hold(self, one: Unit, cause: str, since_: float, whom: Address | None, does: str, says: str = "", *, called: str = "") -> None:
        name = called or (self.names.get(whom) or task_names.plain(desk.unit_of(self.world.titles.get(whom, ("its lead", 0.0))[0])) if whom else THE_PERSON)
        one.held = Held(cause, says or one.why, since_, name, _link(whom) if whom else one.who.link, does)

    def _activity(self, who: Address, line: desk.Line) -> str:
        if who not in self.reporting.current or not self.reporting.places[who] <= self.repos or line.route == desk.ONCE:
            return ""
        when, text = self.says.get((who, line.unit), (0.0, ""))
        if when < line.said or when > self.now or self.now - when > OLD_S or board.unnoticed(text) or self.world.dealt(line):
            return ""
        if (word := self.reporting.appointed.get(who)) and when <= word.when:
            return ""
        return text

    def activity(self, leaders: set[Address]) -> dict[Address, str]:
        latest: dict[Address, tuple[float, str]] = {}
        for (who, _), line in self.lines.items():
            if who not in leaders or line.route == desk.ONCE:
                continue
            text = self._activity(who, line)
            last, before = latest.get(who, (0.0, ""))
            if line.said > last:
                latest[who] = line.said, text
            elif line.said == last and before != text:
                latest[who] = last, ""
        return {who: text for who, (_, text) in latest.items() if text}

    def at(self, address: Address) -> str:
        its = self.tickets.get(address)
        steps = its["steps"] if its and not its["helps"] else ()
        if ahead := next((text for text, done in steps if not done), ""):
            return threads.one_line(ahead, _LETTERS)
        said = [(line.updated, line.progress) if line.progress else (line.when, line.text) for line in self.reports[address]]
        said += [one for (who, _), one in self.says.items() if who == address]
        return threads.one_line(max(said, default=(0.0, ""))[1], _LETTERS)

    def _earlier(self, writer: Address, lead: Address, unit: str, hand: _Hand) -> readings.Reading | None:
        lead = self.world.now(lead)
        plan = self.reads.plan(lead, unit)
        if plan and (not plan.target or plan.joined):
            return None
        commits: Sequence[str] = ()
        if hand.tip in self.own:
            repo, _, commits = self.own[hand.tip]
        else:
            key = writer, hand.tip
            reports = self.reads.repositories.get(key, ())
            repo = ""
            if len(reports) == 1:
                name, chief, when, first = next(iter(reports))
                if first in self.repos and (name, chief, when) == (unit, lead, hand.when):
                    repo = first
            if not repo:
                pending = {
                    found.state
                    for first in self.read_in[lead, unit]
                    if (
                        found := readings.still_reading(
                            self.reads,
                            writer,
                            lead,
                            unit,
                            first,
                            hand.tip,
                            (),
                            hand.when,
                        )
                    )
                    and found.tip != hand.tip
                }
                if pending:
                    self.unconfirmed[key] = (
                        "an earlier repair may still be due"
                        if pending == {readings.FIX}
                        else "an earlier reading may still be in progress"
                        if pending == {readings.OPEN}
                        else "an earlier reading or repair may still apply"
                    )
                return None
        older = set(commits)
        older.update(tip for tip in self.fixes.get((writer, unit), ()) if (prior := self.reporting.reads.get((writer, unit, tip))) and prior.repo == repo)
        return readings.still_reading(self.reads, writer, lead, unit, repo, hand.tip, older, hand.when)

    def _handed(self, who: Who, unit: str, hand: _Hand, open_: bool) -> Unit:
        line = self.lines.get((who.address, unit))
        disputed = bool(hand.disputed) or not hand.tip
        read = None if disputed else self.reporting.direct(who.address, unit, hand.tip, hand.receipt)
        one = self._unit(who, unit, line)
        one.people = self.sentence((who.address, unit))
        one.tip, one.since, one.now, one.closed = hand.tip, hand.began, False, not open_
        one.ticket = next((x.ticket for x in (line, read) if x and x.tip == hand.tip and x.ticket), one.ticket)
        lead, whom = one.lead or self.lead, self._hears(one)
        if lead and not disputed and (not read or read.state == readings.VOID):
            earlier = self._earlier(who.address, lead, unit, hand._replace(when=hand.receipt.said) if hand.receipt else hand)
            if earlier and earlier.tip != hand.tip:
                read = earlier
        one.round = read.round if read else 0
        said = (read.ended or read.when) if read else 0.0
        reader = self.reporting.reader(hand.receipt, read) if read else None
        if reader and read:
            model = read.model.partition("/")[2]
            if not model and read.target.get("model") == read.model:
                model = read.model
            person = Who(reader, "", "", QUIET, read.ended) if read.ended else self.who(reader)
            status = "has read" if read.ended else "reads" if read.began and person.state == ALIVE else "waits"
            one.reader = _Reader(person, model if re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._+-]*", model) else "", status)
        if self._goes((who.address, unit)):
            self.unconfirmed.pop((who.address, hand.tip), None)
            told = self.world.mark(line.key).first if line else 0.0
            one.since = self.came.get(hand.tip, Came(told or hand.began)).line
            one.state, one.next, one.by = GOING, "goes live by itself", "the harness"
            self._hold(one, RUNNING, one.since, whom, "looks why it doesn't run yet", "it goes live by itself")
            return self._asked(one, self.asks[who.address].get(unit, ()))
        if read and read.state == readings.OPEN:
            one.state = READING
            one.since = self.reporting.began(read)
            began = time.strftime("reading began at %H:%M:%S %Z", time.localtime(one.since)) if read.began else ""
            its = f"its reader, {one.reader.model}" if one.reader and one.reader.model else "its reader"
            one.next, one.by = "the verdict", its
            if not read.began:
                one.next, one.why = "a reader begins", "no start has been recorded"
                self._hold(one, READER, one.since, whom, "names another reader if none begins")
            elif not one.reader:
                one.why = "the verdict is pending"
                one.held = Held(VERDICT, f"{began}. Current activity is unknown", one.since, its, "", "returns the verdict")
            elif one.reader.who.state == ALIVE:
                self._hold(one, VERDICT, one.since, reader, "says whether it may go, or what is wrong", f"{began}. The reader is at work", called=its)
            else:
                one.why = "its reader isn't at work right now"
                self._hold(one, VERDICT, one.since, whom, "wakes its reader, or names another one", f"{began}. The reader is idle")
        elif read and read.state == readings.FIX:
            one.state, one.since = REPAIR, said
            what = f"repairs {read.counted()}, then hands it in for round {read.round + 1}"
            one.next, one.by = what, one.name if open_ else self.called(whom)
            if not open_:
                one.why = "whoever wrote it is closed, so somebody has to take it up"
                self._hold(one, SILENCE, said, whom, "gives the repair to somebody")
            elif who.state != ALIVE and not who.requested:
                one.why = "nobody is at it right now"
                self._hold(one, SILENCE, max(said, who.last), whom, "wakes it for the repair", "it has to repair something, and nobody is at it")
        elif read and read.state == readings.GO:
            one.state, one.since = READY, said
            one.next, one.by = "lands on the main line", self._puts(hand, whom)
            self._hold(one, LANDING, one.since, whom, self._lands(hand), "read and right")
        else:
            chief = self.world.now(lead) if lead else None
            plan = self.reads.plan(chief, unit) if chief else None
            stop = self.reads.stopped(chief, unit) if chief else None
            joined = self.reads.read_with(chief, unit, read)[0] if chief else ""
            prior = self.reads.of(hand.tip)
            if not stop and (disputed or prior and prior.state != readings.VOID):
                one.state, one.next, one.by = WAITS, "confirm which review applies", self.called(whom)
                one.why = "The records disagree about this submission." if disputed else "A review of this commit could not be matched to this submission."
                self._hold(one, VERDICT, hand.began, whom, "checks which review applies")
            elif plan and not plan.target and not plan.joined and not stop:
                one.state, one.next, one.by = READY, "lands on the main line, nobody has to read it", self._puts(hand, whom)
                self._hold(one, LANDING, hand.began, whom, self._lands(hand), "nobody has to read it")
            elif not (plan or read or stop or self.reads.queued(who.address, hand.tip)) and (who.address, hand.tip) not in self.unconfirmed:
                one.state, one.next, one.by = WAITS, "is taken in", self.called(whom)
                one.why = "it is handed in"
            elif joined and not stop:
                one.state, one.next, one.by = WAITS, f"is read with {joined}", "the harness"
            else:
                why = "readers are stopped" if stop else self.reads.why_waits(who.address, hand.tip) or (read.why if read and read.why != readings.FULL else "")
                one.state, one.next, one.by = WAITS, "a reader begins", "the harness"
                one.why = threads.one_line(why, _LETTERS) or "no reader has it yet"
                if stop:
                    self._hold(one, STOPPED, max(hand.began, stop.when), whom, "lets readers begin again")
                else:
                    self._hold(
                        one,
                        READER,
                        hand.began,
                        whom,
                        "names another reader, if this takes too long",
                    )
        one = self._asked(one, self.asks[who.address].get(unit, ()))
        if possible := self.unconfirmed.get((who.address, hand.tip)):
            role, contact = ("The writer", who.address) if open_ else ("The lead", whom)
            doubt = f"the hand-in repository is unconfirmed, so {possible}"
            step = f"{doubt}. {role} can confirm which repository it came from."
            if one.held and one.held.cause == READER:
                one.next, one.why = step, doubt
                one.by = one.name if open_ else self.called(whom)
                self._hold(
                    one,
                    READER,
                    one.held.since,
                    contact,
                    "confirms the repository of this hand-in",
                )
            else:
                if one.held and one.held.cause == STOPPED:
                    one.next, one.by = "readers are stopped", self.called(whom)
                    one.held = one.held._replace(does="checks the repository before deciding how to proceed")
                one.next = f"{one.next} · {step}"
                one.why = f"{one.why} · {doubt}" if one.why else doubt
                if one.held:
                    one.held = one.held._replace(says=f"{one.held.says} · {doubt}")
        return one

    def _puts(self, hand: _Hand, whom: Address | None) -> str:
        return "the harness" if hand.when >= self.lands else self.called(whom)

    def _lands(self, hand: _Hand) -> str:
        return "sees in `harness live` what it waits for" if hand.when >= self.lands else "puts it on the main line"

    def _works(self, who: Who, name: str, line: desk.Line | None, asks: Sequence[desk.Ask]) -> Unit:
        one = self._unit(who, name, line)
        its = self.tickets.get(who.address)
        begun = [at for at in (its["since"] if its else 0.0, self.world.noted.get(who.address, 0.0)) if at]
        one.since = min(begun, default=0.0) or who.requested or self.world.began.get(who.address, 0.0) or who.last
        steps: Sequence[tuple[str, bool]] = [(text, bool(done)) for text, done in its["steps"]] if its else ()
        ahead = next((text for text, done in steps if not done), "")
        state = self.how(who.address)
        one.by = one.name
        if ahead:
            number = next(n for n, (_, done) in enumerate(steps, 1) if not done)
            one.next = f"step {number} of {len(steps)}: {threads.one_line(ahead, _LETTERS)}"
        else:
            one.next = "hands it in or reports"
        shift, rest = self.rests.get(who.address, (0.0, None))
        whom = self._hears(one)
        works = state in desk.WORKS and state != threads.WAITS or state == "queued" or bool(who.requested)
        if state == threads.WAITS:
            one.state, one.since = WAITS, who.last
            one.why = "a question or a click in its conversation"
            one.next, one.by = "an answer", THE_PERSON
            self._hold(one, PERSON, who.last, None, "answers in its conversation")
        elif works:
            pass
        elif rest and rest["until"] and rest["until"] + shift > self.now:
            one.state, one.since = WAITS, who.last
            one.why = f"rests until {desk.clock(rest['until'] + shift)}"
            self._hold(one, STOPPED, who.last, whom, "wakes it sooner if it is needed", f"{one.why}, and then goes on by itself")
        elif state in threads.BY_HAND or rest and rest["at"]:
            by = rest["by"] if rest else ""
            whose = self.world.now(neighbours.address(by)) if by and by not in (threads.PERSON, threads.AGENT) else None
            name = THE_PERSON if by == threads.PERSON else self.called(whose) if whose else "somebody"
            reason = f": {threads.one_line(rest['why'], _LETTERS)}" if rest and rest["why"] else ""
            one.state, one.why = WAITS, f"{name} has stopped it{reason}"
            one.since = rest["at"] + shift if rest and rest["at"] else who.last
            whom = self._hears(one, whose) if whose else whom
            action = "writes to it or settles its thread" if who.stopped else "lets it go on, or closes it"
            one.next = f"its lead {action}" if who.stopped else "goes on, or is closed"
            one.by = self.called(whom)
            self._hold(one, STOPPED, one.since, whom, action)
        else:
            one.state, one.since = WAITS, who.last
            one.why = "it rests"
            one.next, one.by = f"goes on with {one.next}" if ahead else "goes on, or is closed", self.called(whom)
            one.rests = True
            said = f"it said last: {threads.one_line(line.text, _LETTERS)}" if line else ""
            unread = bool(line and self.world.mark(line.key).seen < line.at)
            self._hold(one, SILENCE, who.last, whom, "says how it goes on, or closes it", said + ", and nobody has read that yet" * unread)
        return self._asked(one, asks)

    def _asked(self, one: Unit, asks: Iterable[desk.Ask]) -> Unit:
        if one.who.requested and one.state in (BUILDING, REPAIR) and not one.closed:
            if self.now - one.who.requested >= _START_S:
                one.why = one.who.now
                self._hold(
                    one,
                    START,
                    one.who.requested,
                    self._hears(one),
                    "checks why its turn hasn't begun",
                )
        for ask in sorted(asks, key=lambda x: x.when, reverse=True):
            if ask.kind == desk.WORD:
                one.questions.append(threads.one_line(ask.text, _LETTERS))
            if one.state == GOING:
                continue
            if ask.kind in (desk.LIMIT, desk.STOPPED) and self.how(one.who.address) in desk.WORKS | threads.REQUESTED:
                continue
            if ask.kind == desk.RESTS and ask.text and one.rests and one.held:
                one.why = f"it rests, and said last: {threads.one_line(ask.text, _LETTERS)}"
                one.held = one.held._replace(says=f"it said last: {threads.one_line(ask.text, _LETTERS)}")
            if ask.kind == desk.RESTS:
                continue
            whom = self._hears(one, ask.lead)
            to, text = self.called(whom), threads.one_line(ask.text, _LETTERS)
            one.rests = False
            if ask.kind == desk.WORD:
                one.why = f"asks {to}: {text}"
                if one.state == WAITS or one.who.state != ALIVE:
                    one.state, one.next, one.by = WAITS, "an answer", to
                    one.since = ask.when
                    self._hold(one, ANSWER if whom else PERSON, ask.when, whom, "answers", text)
            elif ask.kind == desk.DONT:
                one.why = one.why or f"says don't: {text}"
            elif ask.kind == desk.LIMIT:
                itself = ask.meanwhile == desk.ITSELF
                one.state, one.since = STUCK, ask.when
                one.why = f"its account is empty: {text}"
                one.next, one.by = ("goes on by itself", "the harness") if itself else ("goes on with another provider, or once there is room", to)
                does = "can give it another provider before it goes on by itself" if itself else "gives it another provider, or waits until there is room"
                self._hold(one, ACCOUNT, ask.when, whom, does, text)
            elif ask.text.startswith(readings.STOOD):
                one.state, one.why, one.since = STUCK, text, ask.when
                one.next, one.by = "gets it going again", to
                self._hold(one, ANSWER, ask.when, whom, "decides how it goes on", text)
            else:
                one.state, one.why, one.since = STUCK, text, ask.when
                one.next, one.by = "gets it going again", to
                cause = ERROR if ask.kind == desk.STOPPED else ANSWER if whom else PERSON
                self._hold(
                    one,
                    cause,
                    ask.when,
                    whom,
                    "gets it going again",
                    text.removeprefix(CAUSES[ERROR]).lstrip(": ") if cause == ERROR else f"it says that it is stuck: {text}",
                )
        return one


def _first_release(runs: running.Runs, since: float, now: float) -> dict[str, tuple[str, float]]:
    from harness_core import wish_to_live

    start = bisect_left(runs.versions, since, key=lambda version: version[1])
    versions = runs.versions[start:]
    if not versions or versions[-1][1] > now:
        return {}
    before = [runs.versions[start - 1][0]] if start else []
    commits = own_changes.commits(runs.repo, [runs.tip], before)
    if any(tip not in commits for tip, _ in versions):
        return {}
    return wish_to_live.first_live(versions, commits)


def _tips(repo: Path, ref: str) -> dict[str, float]:
    log = parity.read(repo, "log", "-g", "-n", "200", "--date=unix", "--format=%H%x00%gd", ref, "--")
    rows = [row.split("\0") for row in log.decode(errors="replace").splitlines() if "@{" in row]
    return {oid: float(when.rpartition("@{")[2].rstrip("}")) for oid, when in rows}


def _stands(
    has: Mapping[tuple[str, str], tuple[int, int]], own: Sequence[str], there: str, merges: Mapping[str, list[str]] | None = None, *, complete: bool = False
) -> bool:
    heads = set(own if complete else own[:1])
    for part in own:
        if part not in heads:
            continue
        if merges and part in merges:
            heads.update(merges[part])
            continue
        kept, total = has.get((part, there), (0, 0))
        if not total or kept < _STANDS * total or complete and part == own[0] and kept != total:
            return False
    return _enough(has, own, there)


def _enough(has: Mapping[tuple[str, str], tuple[int, int]], own: Iterable[str], there: str) -> bool:
    its = [has[one, there] for one in own if (one, there) in has]
    many = sum(n for _, n in its)
    return many >= _ENOUGH and sum(n for n, _ in its) >= _STANDS * many


def _files(state: Path) -> neighbours_list.World | None:
    with suppress(*neighbours.broken()), neighbours.opened(state) as db:
        return neighbours_list.active(db) if db else None
    return None


def _links(look: Look, units: Sequence[Unit]) -> list[Link]:
    found: list[Link] = []
    now = {unit.who.address: unit for unit in reversed(units)}
    of = {unit.tip: unit for unit in units if unit.tip}
    for unit in units:
        if unit.lead in now and unit.lead != unit.who.address:
            parent = now[unit.lead]
            past = unit.closed and unit.lead in look.reporting.subjects and who_hears.leads(look.world, unit.who.address) == unit.lead
            if not task_names.leads(parent.who.title) or unit.lead in unit.over or past:
                found.append(Link(unit.id, parent.id, PART, "it has its work from there"))
        below = [of[tip] for tip in look._below(unit.tip) & of.keys() if of[tip].who.address != unit.who.address]  # pyright: ignore[reportPrivateUsage]
        under = {one.id for other in below for one in below if one.tip in look._below(other.tip)}  # pyright: ignore[reportPrivateUsage]
        found += [Link(unit.id, one.id, AFTER, "it has its commits") for one in below if one.id not in under]
    if look.files:
        found += _same(look, look.files, now)
    return found


def _same(look: Look, all_: neighbours_list.World, now: Mapping[Address, Unit]) -> list[Link]:
    size: Counter[Address] = Counter()
    both: defaultdict[tuple[Address, Address], list[tuple[int, str]]] = defaultdict(list)
    for (id_, path), by in all_.changes.items():
        if id_ not in look.repos:
            continue
        its = {threads.follow(look.world.moves, who): {place for place in places if place} for who, places in by.items()}
        its = {who: places for who, places in its.items() if who in now}
        size.update({who: len(places) or 1 for who, places in its.items()})
        crowd = {place for place, n in Counter(place for places in its.values() for place in places).items() if n > neighbours_list.FEW}
        people, name = sorted(its), path.rpartition("/")[2]
        for n, one in enumerate(people):
            for other in people[n + 1 :]:
                same = sorted(its[one] & its[other] - crowd)
                if same:
                    more = f" and {len(same) - 2} more" if len(same) > 2 else ""
                    both[one, other].append((len(same), f"{name} ({', '.join(same[:2])}{more})"))
                elif len(people) <= neighbours_list.FEW and not (its[one] and its[other]):
                    both[one, other].append((1, name))
    much = {pair: sum(n for n, _ in where) for pair, where in both.items()}
    much = {(one, other): n for (one, other), n in much.items() if n >= neighbours_list.SMALL * min(size[one], size[other])}
    best: defaultdict[Address, list[tuple[Address, Address]]] = defaultdict(list)
    for pair in sorted(much, key=lambda pair: -much[pair]):
        for who in pair:
            best[who].append(pair)
    found: list[Link] = []
    for one, other in much:
        if all((one, other) in best[who][:_MOST] for who in (one, other)):
            where = [text for _, text in sorted(both[one, other], reverse=True)]
            more = f" and {len(where) - 3} more files" if len(where) > 3 else ""
            found.append(Link(now[one].id, now[other].id, SAME, ", ".join(where[:3]) + more))
    return found


def _where(look: Look, units: Sequence[Unit], of: Mapping[tuple[str, str], int]) -> None:
    found: defaultdict[str, Counter[int]] = defaultdict(Counter)
    now = {unit.who.address: unit.id for unit in units if unit.now}
    for place, by in look.files.changes.items() if look.files else ():
        if (part := of.get(place)) is not None:
            for who in {now[one] for who in by if (one := threads.follow(look.world.moves, who)) in now}:
                found[who][part] += 1
    commits: defaultdict[tuple[str, Path], defaultdict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    for unit in units:
        if its := look.own.get(unit.tip):
            for commit in its[2]:
                commits[its[0], its[1]][commit].add(unit.id)
    for (repo, folder), whose in commits.items():
        with suppress(HarnessError, OSError):
            for commit, paths_ in older_git.files_of(folder, whose).items():
                for path in paths_:
                    if (part := of.get((repo, path))) is not None:
                        for id_ in whose[commit]:
                            found[id_][part] += 1
    for unit in units:
        unit.parts = [part for part, _ in found[unit.id].most_common(_MOST)]


def _today(now: float) -> float:
    return datetime.fromtimestamp(now).astimezone().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


def _numbered(names: Sequence[str]) -> list[str]:
    many = Counter(name.casefold() for name in names)
    numbers = Counter[str]()
    taken, found = {*many}, list[str]()
    for name in names:
        key = name.casefold()
        if many[key] > 1:
            numbers[key] += 1
            while f"{key} {numbers[key]}" in taken:
                numbers[key] += 1
            name = f"{name} {numbers[key]}"
            taken.add(name.casefold())
        found.append(name)
    return found


def _apart(units: Sequence[Unit]) -> None:
    units = sorted(units, key=lambda one: one.id)
    many = Counter(unit.name.casefold() for unit in units)
    tickets = Counter((unit.name.casefold(), unit.ticket) for unit in units)
    more = [
        f"{unit.name} ({unit.ticket})" if many[unit.name.casefold()] > 1 and unit.ticket and tickets[unit.name.casefold(), unit.ticket] == 1 else unit.name
        for unit in units
    ]
    for unit, name in zip(units, _numbered(more), strict=True):
        unit.by = name if unit.by == unit.name else unit.by
        unit.name = name


def held_back(graph: Graph, needed: Mapping[str, Sequence[str]]) -> None:
    of: defaultdict[str, list[Unit]] = defaultdict(list)
    for unit in graph.units:
        of[unit.ticket].append(unit)
    behind: list[Unit] = []
    for key, first in needed.items():
        for unit in of.get(key, ()):
            its = [one for other in first for one in of.get(other, ()) if one is not unit]
            graph.links += [Link(unit.id, one.id, NEEDS, f"{key} says that {one.ticket} comes first") for one in its]
            unit.needs = f"needs {' and '.join(first) or 'another ticket'} first"
            idle = [other for other in first if other not in of]
            why = unit.needs + (f", and nobody works on {', '.join(idle)} here" if idle else "")
            unit.why = f"{why} · {unit.why}" if unit.why else why
            if unit.state == READY:
                unit.state, unit.next = WAITS, f"lands once {' and '.join(first) or 'the other ticket'} is done"
            elif not unit.rests:
                continue
            if unit.held:
                does = f"gives {idle[0]} to somebody" if idle else unit.held.does
                unit.held = unit.held._replace(cause=NEEDS, says=why, does=does)
                behind += [unit] * (not idle)
    _first(graph, behind)


def _first(graph: Graph, behind: Collection[Unit]) -> None:
    units = {unit.id: unit for unit in graph.units}
    needs: defaultdict[str, list[Unit]] = defaultdict(list)
    for link in graph.links:
        if link.kind == NEEDS:
            needs[link.one].append(units[link.other])
    for unit in behind:
        seen, one = {unit.id}, unit
        while its := [other for other in needs[one.id] if other.id not in seen]:
            one = next((other for other in its if other.held), its[0])
            seen.add(one.id)
            if not one.held or one.held.cause != NEEDS:
                break
        if one is unit or not unit.held:
            continue
        acts, link, does = (one.held.acts, one.held.link, one.held.does) if one.held else (one.name, one.who.link, "finishes it")
        unit.held = unit.held._replace(acts=acts, link=link, does=f"{does} ({one.public_name or one.ticket})")


def look(
    state: Path,
    project: str = "",
    repos: Collection[str] = (),
    of: Mapping[tuple[str, str], int] | None = None,
    world: desk.World | None = None,
    *,
    page: bool = False,
) -> Graph:
    world = world or desk.world(state, threads.machine())
    its = Look(state, world, project, repos)
    named = Counter(world.projects[who] for who in its.its)
    graph = Graph(project or next((name for name, _ in named.most_common(1)), ""), world.at)
    units = its.units()
    if page:
        units = [unit for unit in units if not (unit.now and unit.who.stopped and world.at - unit.who.stopped > 86_400)]
    quiet = [unit for unit in units if unit.now and unit.rests and world.at - unit.who.last > OLD_S]
    graph.silent = [unit.who for unit in quiet]
    graph.units = [unit for unit in units if unit not in quiet]
    _apart(graph.units)
    graph.old = sorted({*its.old})
    team = its.reporting
    for unit in graph.units:
        unit.over = team.over(unit)
    graph.links = _links(its, graph.units)
    if of:
        _where(its, graph.units, of)
    _inherit(graph)
    _helpers(graph)
    graph.lead, graph.names = its.who(team.lead) if team.lead else None, its.names
    graph.subjects, graph.actors = team.subjects, team.current
    graph.machines = {name for name, _ in world.told.values() if name}
    leaders = set(team.subjects)
    if team.lead:
        leaders.add(team.lead)
    for address in leaders | {unit.who.address for unit in graph.units}:
        person = its.who(address)
        graph.people[address] = person, person.now or its.at(address)
    graph.activity = its.activity(leaders)
    begins, told = _today(world.at), dict[str, float]()
    for key in its.lines:
        when, how = its.finished(key) if key in its.hands else (0.0, "")  # pyright: ignore[reportPrivateUsage]
        if how == desk.LIVE:
            if when >= told.get(key[1], 0.0):
                told[key[1]] = when
                graph.titles[key[1]] = its.sentence(key)
                graph.live_tips[key[1]] = its.hands[key].tip
        elif how and world.at - when < OLD_S * 4:
            (graph.unseen if how == _UNSEEN else graph.back).append((key[1], when))
    graph.before = sorted(told.items(), key=lambda one: -one[1])
    graph.live = [(name, at) for name, at in graph.before if at >= begins]
    graph.repos = its.repos
    graph.waits = [Wait(f"matter:{one.id}", one.title, one.at, _link((world.here, one.thread))) for one in words.waiting(state, graph.project, world.at)]
    for row in words.elsewhere(state, "", graph.project):
        if row["waits"]:
            many = f"{row['waits']} question{'s' if row['waits'] > 1 else ''}"
            graph.waits.append(
                Wait(
                    f"words:{row['thread']}",
                    f"{many} of the list of {desk.unit_of(row['called']) or 'their lead'} on {row['name']}: `harness desk open` there",
                    0,
                    _link((row["machine"], row["thread"])),
                )
            )
    for unit in graph.units:
        if unit.by == THE_PERSON:
            graph.waits.append(Wait(unit.id, f"{unit.name} waits for {unit.why}", unit.since, unit.who.link))
    if world.trouble:
        graph.trouble.append(world.trouble)
    if graph.unseen:
        graph.trouble.append(
            f"On the main line in the last two days, and nobody can say on this machine whether it runs: {_some([name for name, _ in graph.unseen], 8)}"
        )
    if graph.back:
        graph.trouble.append(f"Was live and was taken back: {_some([name for name, _ in graph.back], 8)}")
    if missing := [unit.name for unit in graph.units if not unit.now and unit.tip in its.missing]:
        graph.trouble.append(f"Whether these have landed can't be seen on this machine, it doesn't have their commits: {_some(missing, 8)}")
    if unsure := [unit.name for unit in graph.units if (unit.who.address, unit.tip) in its.unconfirmed]:
        graph.trouble.append(f"An earlier reading or repair may still apply. The repository of the hand-in is unconfirmed for {_some(unsure, 8)}.")
    machines = {unit.who.address[0] for unit in graph.units}
    graph.trouble += [f"{world.told.get(one, (one,))[0]}: {why}" for one in sorted(machines) if (why := world.machines.get(one) or world.lost.get(one))]
    return graph


def _tickets(keys: Collection[str], names: bool) -> tuple[dict[str, str], dict[str, list[str]], str]:
    good = [key for key in sorted(keys) if colophon_tickets.PROJECT_KEY_RE.fullmatch(key.rpartition("-")[0])]
    those = [f"key IN ({', '.join(some)})" for some in batched(good, _KEYS)]

    def asks(what: str) -> list[Row]:
        return colophon_tickets.call(["issue", "list", what, "--all", "--json"], timeout=8) or []

    def first(key: str) -> list[str]:
        links: Row = colophon_tickets.call(["issue", "view", key, "--json"], timeout=8)["links"]
        its = [
            str(one["issue"]["key"])
            for one in links["items"]
            if (one["type"], one["direction"]) == ("blocks", "inward") and one["issue"].get("status_category") != "done"
        ]
        return [*its, *["other tickets"] * bool(its and links.get("next"))]

    called: dict[str, str] = {}
    needed: dict[str, list[str]] = {}
    faults = (HarnessError, LookupError, TypeError, OSError)
    why = ""
    with ThreadPoolExecutor(8) as pool:
        named = [pool.submit(asks, these) for these in those if names]
        held = [pool.submit(asks, f"{these} AND blocked()") for these in those]
        for one in named:
            with suppress(*faults):
                called |= {str(row["key"]): threads.one_line(row["summary"], 80) for row in one.result()}
        for one in held:
            try:
                needed |= {str(row["key"]): [] for row in one.result() if row["status_category"] != "done"}
            except faults:
                why = "Colophon doesn't say right now which tickets have to wait for others"
        for key, one in [(key, pool.submit(first, key)) for key in [*needed][:_NAMED]]:
            with suppress(*faults):
                needed[key] = one.result()
    return called, needed, why


def whole(
    state: Path,
    project: str,
    repos: Collection[str],
    of: Mapping[tuple[str, str], int] | None = None,
    world: desk.World | None = None,
    *,
    names: bool = False,
    page: bool = False,
) -> tuple[Graph, dict[str, str]]:
    graph = look(state, project, repos, of, world, page=page)
    called, needed, why = _tickets({unit.ticket for unit in graph.units if unit.ticket}, names)
    if why:
        graph.unsure = why
        graph.trouble.append(why)
        for unit in graph.units:
            if unit.state == READY and unit.ticket:
                unit.why = f"whether {unit.ticket} has to wait for another ticket can't be seen right now"
                unit.held = unit.held and unit.held._replace(says=unit.why)
    held_back(graph, needed)
    return graph, called


def _some(names: Sequence[str], most: int) -> str:
    return ", ".join(names[:most]) + (f" and {len(names) - most} more" if len(names) > most else "")


def _inherit(graph: Graph) -> None:
    of = {link.one: link.other for link in graph.links if link.kind == PART}
    units = {unit.id: unit for unit in graph.units}
    for unit in graph.units:
        seen, one = {unit.id}, unit
        while not one.ticket and (up := of.get(one.id)) and up not in seen:
            seen.add(up)
            one = units[up]
        unit.ticket = one.ticket


def _helpers(graph: Graph) -> None:
    units = {unit.id: unit for unit in graph.units}
    helps: defaultdict[str, list[str]] = defaultdict(list)
    for link in graph.links:
        if link.kind == PART and units[link.one].who.state == ALIVE:
            helps[link.other].append(units[link.one].name)
    for id_, names in helps.items():
        unit = units[id_]
        if unit.rests:
            unit.state, unit.next, unit.by = WAITS, "goes on once they are back", unit.name
            unit.rests, unit.held = False, None
            unit.why = f"its helpers work: {', '.join(names[:3])}" + (f" and {len(names) - 3} more" if len(names) > 3 else "")


_IS: Final = {
    **{WAITS: "waits", BUILDING: "is being built", READING: "awaits a verdict"},
    **{REPAIR: "is being repaired", READY: "is ready", GOING: "is going live", STUCK: "is stuck"},
}


def _rank(unit: Unit) -> tuple[int, bool, float]:
    return STATES.index(unit.state), unit.rests, -unit.since


def lines(graph: Graph, tickets: Mapping[str, str], most: int = LINES) -> list[str]:
    now = graph.at
    many = Counter(unit.state for unit in graph.units)
    lead = graph.lead
    head = f"{graph.project} · {desk.clock(now)} · {len(graph.units)} open {'piece' if len(graph.units) == 1 else 'pieces'}: " + (
        ", ".join(f"{many[state]} {state}" for state in STATES if many[state]) or "none"
    )
    out = [head]
    if lead:
        out.append(f"Led by {desk.unit_of(lead.title) or lead.address[1][-8:]} on {lead.machine}, {lead.state}, last {since(now - lead.last)} ago")
    asks, crowd, blind = (max(n, most - LINES) for n in (_ASKS, _GROUPS, _TROUBLE))
    out += [f"! {why}" for why in graph.trouble[:blind]]
    if len(graph.trouble) > blind:
        out.append(f"! and {len(graph.trouble) - blind} more that nobody can say right now")
    out.append(f"Waits for the person: {len(graph.waits) or 'nothing'}")
    out += [f"  ? {wait.asks}" + (f" (since {since(now - wait.since)})" if wait.since else "") for wait in graph.waits[:asks]]
    if len(graph.waits) > asks:
        out.append(f"  … and {len(graph.waits) - asks} more: `harness desk open`")
    names = {unit.id: unit.name for unit in graph.units}
    states = {unit.id: unit.state for unit in graph.units}
    more: defaultdict[str, list[str]] = defaultdict(list)
    for link in graph.links:
        if link.kind == SAME:
            more[link.one].append(f"same files as {names[link.other]}")
            more[link.other].append(f"same files as {names[link.one]}")
        elif link.kind == AFTER:
            more[link.one].insert(0, f"after {names[link.other]}, which {_IS[states[link.other]]}")
        elif link.kind == NEEDS:
            continue
        else:
            more[link.one].append(f"part of {names[link.other]}")
    keys = {unit.ticket for unit in graph.units}
    left = most - len(graph.units) - len(keys) - len(out) - 4
    short = left < 0
    resting = [unit for unit in graph.units if unit.rests] if short else []
    whole = {unit.id for unit in sorted(graph.units, key=_rank)[: max(0, left)]}
    groups: defaultdict[str, list[Unit]] = defaultdict(list)
    for unit in graph.units:
        if unit not in resting:
            groups[unit.ticket].append(unit)
    body: list[str] = []
    for key, its in sorted(groups.items(), key=lambda one: (not one[0], min(map(_rank, one[1])))):
        its.sort(key=_rank)
        title = f"{key} {tickets.get(key, '')}".rstrip() if key else "Without a ticket"
        if short and key and len(its) == 1:
            [row] = _row(its[0], more[its[0].id], now, True)
            body.append(row.strip() if row.strip().startswith(key) else f"{key} {row.strip()}")
            continue
        body.append(title)
        for unit in its:
            body += _row(unit, more[unit.id], now, unit.id not in whole)
    whom: defaultdict[str, list[Unit]] = defaultdict(list)
    for unit in sorted(resting, key=lambda unit: -unit.since):
        whom[unit.by].append(unit)
    rest = ["Rest, and somebody says how they go on or closes them"] if whom else []
    ranked = sorted(whom.items(), key=lambda one: -len(one[1]))
    for by, its in ranked[:crowd]:
        some = ", ".join(f"{unit.name} {since(now - unit.since)}" for unit in its[:6])
        whose = (desk.unit_of(lead.title) if lead else "") or by if by == "its lead" else by
        rest.append(f"  {whose}: {len(its)} ({some}{', …' if len(its) > 6 else ''})")
    if len(ranked) > crowd:
        rest.append(f"  … and {sum(len(its) for _, its in ranked[crowd:])} with {len(ranked) - crowd} others")
    tail = [
        *rest,
        f"Live today: {len(graph.live) or 'nothing'}"
        + (": " + ", ".join(f"{name} {desk.clock(at)[:5]}" for name, at in graph.live[:8]) if graph.live else "")
        + (f" and {len(graph.live) - 8} more" if len(graph.live) > 8 else ""),
    ]
    if stands := causes(graph):
        cause, time_, its = stands[0]
        tail.append(
            f"Stand still: {sum(len(some) for _, _, some in stands)} for {_long(sum(one[1] for one in stands))} together, most of it for this: {CAUSES[cause][0].lower()}{CAUSES[cause][1:]} ({_long(time_)}). Who can do something now: `harness desk graph --waits`"
        )
    if graph.silent:
        some = ", ".join(desk.unit_of(who.title) for who in graph.silent[:6])
        tail.append(f"Rest for half a day and more without a word: {len(graph.silent)} ({some}{', …' if len(graph.silent) > 6 else ''})")
    if graph.old:
        some = ", ".join(graph.old[:6])
        tail.append(
            f"Handed in long ago, not on the line, and nobody has said what became of it: {len(graph.old)} ({some}{', …' if len(graph.old) > 6 else ''})"
        )
    room = most - len(out) - len(tail) - 1
    if len(body) > room:
        left = sum(" · next: " in row or "    next: " in row for row in body[room:])
        body = [*body[:room], f"… and {left} pieces more: `harness desk graph --all`"]
    return [*out, *body, *tail]


def _row(unit: Unit, more: Sequence[str], now: float, short: bool) -> list[str]:
    who = unit.who
    how = unit.state + (f", round {unit.round}" if unit.round else "")
    head = f"  {unit.name} · {how} for {since(now - unit.since)} · {who.machine}, {who.state}"
    then = f"next: {unit.next}" + (f" ({unit.by})" if unit.by != unit.name else "")
    if short:
        why = unit.why if unit.state in (WAITS, STUCK) and not unit.rests and unit.now else ""
        return [f"{head} · {then}" + (f" · {unit.needs}" if unit.needs else f" · {threads.one_line(why, 70)}" if why else "")]
    if unit.why:
        then += f" · because {unit.why}" if unit.state in (WAITS, STUCK) else f" · {unit.why}"
    if more:
        then += " · " + "; ".join(more[:3]) + (f"; {len(more) - 3} more links" if len(more) > 3 else "")
    return [f"{head}, {since(now - who.last)} ago", f"    {then}"]


def exact(unit: Unit, want: str) -> bool:
    return want in (unit.name.casefold(), unit.original.casefold(), unit.ticket.casefold(), unit.id, unit.who.address[1].casefold(), unit.who.link.casefold())


def find(graph: Graph, name: str) -> list[Unit]:
    want = name.casefold().strip()
    if len(want) < _WORD:
        return []
    if matches := [unit for unit in graph.units if exact(unit, want)]:
        return matches
    if len(want) >= 7 and (its := [unit for unit in graph.units if unit.tip.startswith(want)]):
        return its
    words_ = want.split()
    named = [unit for unit in graph.units if all(word in unit.name.casefold() for word in words_)]
    return named or [unit for unit in graph.units if all(word in f"{unit.name} {unit.who.title} {unit.says}".casefold() for word in words_)]


def was(graph: Graph, name: str) -> list[str]:
    want = name.casefold().strip()
    its = [
        *((one, at, "is live") for one, at in graph.before),
        *((one, at, "came onto the main line, and nobody can say here whether it runs,") for one, at in graph.unseen),
        *((one, at, "was live and was taken back") for one, at in graph.back),
    ]
    return [f"{one} {what} since {time.strftime('%d %b', time.localtime(at))}, {desk.clock(at)}." for one, at, what in its if want and want in one.casefold()]


def _with(who: Who, now: float) -> str:
    return f"{who.machine}, {who.state}, {since(now - who.last)} ago"


def piece(graph: Graph, unit: Unit, tickets: Mapping[str, str], me: Address) -> list[str]:
    now, units = graph.at, {one.id: one for one in graph.units}
    how = unit.state + (f", round {unit.round}" if unit.round else "")
    out = [f"{unit.name} · {how} for {since(now - unit.since)}" + (f" · {unit.ticket} {tickets.get(unit.ticket, '')}".rstrip() if unit.ticket else "")]
    if unit.says and unit.says.casefold() != unit.name.casefold():
        out.append(f"  {unit.says}")
    here = Counter(one.held.link for one in graph.units if one.held)

    def person(what: str, who: Who, at: str) -> str:
        its = f", {here[who.link]} pieces wait for them" if here[who.link] > 1 else ", 1 piece waits for them" if here[who.link] else ""
        you = " (you)" if who.address == me else ""
        name = graph.names.get(who.address) or desk.unit_of(who.title)
        return f"{what}: {name}{you} · {_with(who, now)}" + (f" · at: {at}" if at else "") + its + f" · {who.link}"

    if unit.closed:
        out.append("Writer: nobody, its conversation is closed")
    else:
        at = graph.people[unit.who.address][1]
        out.append(person("Writer", unit.who, "" if at in unit.next else at))
    top = graph.lead.address if graph.lead else None
    for address in unit.over:
        who, at = graph.people[address]
        out.append(person("Lead" if address == top else "Captain", who, at))
    if not unit.over:
        out.append("No reporting relationship is confirmed.")
    if reader := unit.reader:
        out.append(f"Reader: {reader.model or 'a reader'} · {reader.reads}, round {unit.round} · {reader.who.link}")
    out.append(f"Next: {unit.next}" + (f" ({unit.by})" if unit.by != unit.name else ""))
    for question in unit.questions:
        if not unit.held or unit.held.says != question:
            out.append(f"Question: {question}")
    if held := unit.held:
        who = "you" if held.link == _link(me) else held.acts
        says, cause = _more(unit), CAUSES[held.cause]
        out.append(f"Held back for {since(now - held.since)}: {cause[0].lower()}{cause[1:]}" + (f" ({says})" if says else ""))
        if held.link:
            out.append(f"  Now: {who} · {held.does}" + (f" · {held.link}" if who != "you" else ""))
    else:
        out.append("Held back: by nothing" + (f". But {unit.needs}" if unit.needs else ""))

    def named(id_: str) -> str:
        one = units[id_]
        return f"{one.name} ({', '.join(filter(None, (one.ticket, one.state)))})"

    def some(kind: str, up: bool) -> list[str]:
        return [named(link.other if up else link.one) for link in graph.links if link.kind == kind and unit.id == (link.one if up else link.other)]

    for what, its in (
        ("Waits for", some(NEEDS, True)),
        ("Makes possible", some(NEEDS, False)),
        ("Stands on the commits of", some(AFTER, True)),
        ("On its commits stand", some(AFTER, False)),
        ("Its helpers", some(PART, False)),
    ):
        if its or what == "Makes possible":
            out.append(f"{what}: {_some(its, 8) or 'no ticket waits for it'}")
    if its := [
        f"{units[link.other if link.one == unit.id else link.one].name}: {link.why}"
        for link in graph.links
        if link.kind == SAME and unit.id in (link.one, link.other)
    ]:
        out += ["Changes the same files, and that holds nobody back:", *(f"  {one}" for one in its)]
    return out


def _more(unit: Unit) -> str:
    says = unit.held.says if unit.held else ""
    return "" if says in ("it rests", "read and right") else says


def causes(graph: Graph) -> list[tuple[str, float, list[Unit]]]:
    its: defaultdict[str, list[tuple[float, Unit]]] = defaultdict(list)
    for unit in graph.units:
        if unit.held:
            its[unit.held.cause].append((max(0.0, graph.at - unit.held.since), unit))
    found = [
        (cause, sum(time_ for time_, _ in some), [unit for _, unit in sorted(some, key=lambda one: (-one[0], one[1].name))]) for cause, some in its.items()
    ]
    return sorted(found, key=lambda one: -one[1])


def _long(seconds: float) -> str:
    return since(seconds) if seconds < 7200 else f"{seconds / 3600:.0f} h"


def still(graph: Graph, me: Address, most: int = LINES) -> list[str]:
    groups = causes(graph)
    n, all_ = sum(len(its) for _, _, its in groups), len(graph.units)
    mine = sum(bool(unit.held and unit.held.link == _link(me)) for unit in graph.units)
    out = [
        f"{graph.project} · {desk.clock(graph.at)} · {n} of {all_} open pieces stand still, {_long(sum(time_ for _, time_, _ in groups))} together"
        + (f" · {mine} of them wait for you" if mine else "")
    ]
    out += [f"! {why}" for why in graph.trouble[:_TROUBLE]]
    tail: list[str] = []
    if more := len([one for one in graph.waits if one.id not in {unit.id for unit in graph.units}]):
        tail.append(f"The person also has {more} question{'s' if more > 1 else ''} that belong{'' if more > 1 else 's'} to no piece: `harness desk open`")
    if graph.silent:
        tail.append(f"Not counted: {len(graph.silent)} conversations that have rested for half a day and more without a word")
    room = most - len(out) - len(tail) - 2 * len(groups)
    shown = dict.fromkeys((cause for cause, _, _ in groups), 0)
    while room > 0 and (short := [cause for cause, _, its in groups if shown[cause] < len(its)]):
        for cause in short[:room]:
            shown[cause] += 1
        room -= len(short)
    for cause, time_, its in groups:
        [(does, many)] = Counter(cast(Held, unit.held).does for unit in its).most_common(1)
        [(why, often)] = Counter(map(_more, its)).most_common(1)
        does, why = does if many > 1 else "", why if often > 2 else ""
        out.append(
            f"{CAUSES[cause]} · {_long(time_)} in {len(its)} piece{'s' if len(its) > 1 else ''}"
            + (f" · who is named behind it {does}" if does else "")
            + (f" · mostly because {threads.one_line(why, _LETTERS)}" if why else "")
        )
        for unit in its[: shown[cause]]:
            held = cast(Held, unit.held)
            who = "you" if held.link == _link(me) else held.acts
            what = "" if held.does == does else f": {held.does}"
            more = threads.one_line(_more(unit), 2 * _LETTERS)
            says = f" · {more}" if more and _more(unit) != why else ""
            out.append(f"  {unit.name} · {since(graph.at - held.since)} · {who}{what}{says}")
        if len(its) > shown[cause]:
            out.append(f"  … and {len(its) - shown[cause]} more: `harness desk graph --waits --all`")
    return [*out, *tail]


def public(texts: Collection[str], *, config: paths.HarnessPaths | None = None) -> dict[str, str]:
    from harness_core import leak

    private = leak.Denylist.load_optional((config or paths.resolve()).leak_denylist)
    rules = leak.Ruleset.local(private)

    def bad(its: Sequence[str]) -> set[str]:
        hits = leak.scan_text(rules, "\n".join(its)).hits
        if any(not 0 < hit.line <= len(its) for hit in hits):
            return set(its)
        rejected = {its[hit.line - 1] for hit in hits}
        if private:
            for _, pattern in private.regexes():
                rejected.update(text for text in its if pattern.search(text))
        return rejected

    its = {text: threads.one_line(text, 1000) for text in dict.fromkeys(texts) if text}
    if not (odd := bad([*its.values()])):
        return its
    words_ = bad(sorted({word for text in odd for word in text.split()}))
    less = {text: " ".join("…" if hole else " ".join(some) for hole, some in groupby(text.split(), words_.__contains__)) for text in odd}
    less = {text: said if said.strip("… ") else "" for text, said in less.items()}
    still = bad([text for text in less.values() if text]) if any(less.values()) else set[str]()
    clean = {text: less.get(said, said) for text, said in its.items()}
    return {text: said for text, said in clean.items() if said and said not in still}


def _held(held: Held, say: Callable[[str, str], str]) -> Row:
    return {
        "cause": held.cause,
        "says": say(held.says, ""),
        "since": round(held.since),
        "acts": {"title": say(held.acts, "whoever leads it"), "link": held.link},
        "does": say(held.does, ""),
    }


_NOT_SHOWN: Final = "not shown"
_PRIVATE_ID: Final = re.compile(
    r"(?:t3-thread://|\b(?:mcp|thread|node|import|harness:reading):|\b[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}\b|\b[0-9a-f]{8,64}\b)", re.I
)


def work(graph: Graph, *, inside: bool = False) -> Row:
    texts = (
        [
            text
            for unit in graph.units
            for text in (
                unit.name,
                unit.public_name,
                unit.says,
                unit.public_says,
                unit.people,
                unit.next,
                unit.by,
                unit.why,
                unit.who.title,
                unit.who.machine,
                unit.who.now,
            )
        ]
        + [unit.needs for unit in graph.units if unit.needs]
        + [link.why for link in graph.links]
        + [wait.asks for wait in graph.waits]
        + [text for unit in graph.units if unit.held for text in (unit.held.says, unit.held.acts, unit.held.does)]
        + [*graph.subjects.values(), *graph.activity.values()]
        + [unit.reader.model for unit in graph.units if unit.reader]
        + ["Lead", "Captain", "Writer", "Reader", _NOT_SHOWN, *CAUSES.values()]
    )
    if inside:
        fine = {text: text for text in texts if text}
    else:
        machines = graph.machines
        private = re.compile(r"(?<!\w)(?:" + "|".join(map(re.escape, machines)) + r")(?!\w)", re.I) if machines else None
        fine = public([text for text in texts if not _PRIVATE_ID.search(text) and not (private and private.search(text))])

    def say(text: str, other: str = "") -> str:
        return fine.get(text, other)

    def person(who: Who, title: str) -> Row:
        now = say(graph.activity.get(who.address, ""))
        return {
            "title": title or _NOT_SHOWN,
            "link": who.link,
            "machine": who.machine if inside and who.machine else _NOT_SHOWN,
            "state": who.state,
            "last": round(who.last),
            **({"now": now} if now else {}),
        }

    subjects = {who: desk.key(*who) for who, name in graph.subjects.items() if say(name)}
    roles = {_link(who): "Captain" for who in subjects}
    if graph.lead:
        roles[graph.lead.link] = "Lead"
    writers = {unit.who.link for unit in graph.units if not unit.closed and unit.who.address in graph.actors}

    def holder(unit: Unit, held: Held) -> Row:
        if inside:
            return _held(held, say)
        actor = roles.get(held.link, "Writer" if held.link in writers else "")
        if held.cause == VERDICT and unit.reader and unit.reader.who.link == held.link:
            actor = say(unit.reader.model, "Reader")
        elif held.cause != NEEDS and held.link != unit.who.link and held.link not in {_link(who) for who in unit.over}:
            actor = ""
        reason = CAUSES[held.cause] if held.cause in (ACCOUNT, ANSWER, ERROR, SILENCE, STOPPED, PERSON, READER) else held.says
        return _held(held._replace(acts=actor or _NOT_SHOWN, link=held.link if actor else "", says=reason), say)

    def details(unit: Unit) -> Row:
        row: Row = {}
        if captain := next((who for who in (unit.who.address, *unit.over) if who in subjects), None):
            row["subject"] = subjects[captain]
        if reader := unit.reader:
            model = say(reader.model)
            detail = person(reader.who, model)
            if not model:
                detail.pop("title")
            row["readers"] = [detail | {"round": unit.round, "reads": reader.reads}]
        return row

    def label(unit: Unit) -> str:
        if inside:
            return say(unit.name, unit.ticket or _NOT_SHOWN)
        return say(unit.public_name, unit.ticket or say(unit.public_says, _NOT_SHOWN))

    def by(unit: Unit, name: str) -> str:
        if inside or unit.by in ("the harness", THE_PERSON, "its lead", "its reader") or unit.by.startswith("its reader, "):
            return say(unit.by, _NOT_SHOWN)
        if unit.by == unit.name:
            return name
        for who in unit.over:
            if (role := roles.get(_link(who))) and (unit.held.link == _link(who) if unit.held else unit.by == graph.names.get(who)):
                return say(role, _NOT_SHOWN)
        return _NOT_SHOWN

    names = _numbered([label(unit) for unit in graph.units])
    return {
        "format": FORMAT,
        "made": round(graph.at),
        **({"lead": person(graph.lead, "Lead")} if graph.lead else {}),
        **(
            {
                "subjects": [
                    {"id": id_, "name": say(graph.subjects[who]), "says": say(graph.activity.get(who, "")), "captain": person(graph.people[who][0], "Captain")}
                    for who, id_ in sorted(subjects.items())
                ]
            }
            if subjects
            else {}
        ),
        "units": [
            {
                "id": unit.id,
                "name": name,
                "says": say(unit.says) if inside else say(unit.people) or say(unit.public_says),
                "ticket": unit.ticket,
                "state": unit.state,
                "since": round(unit.since),
                "round": unit.round,
                "next": say(unit.next),
                "by": by(unit, name),
                "why": say(unit.why) if inside else say(unit.needs or (CAUSES[unit.held.cause] if unit.held else "")),
                "who": None
                if unit.closed
                else {
                    "title": say(unit.who.title, unit.ticket) if inside else name,
                    "link": unit.who.link,
                    "machine": say(unit.who.machine) if inside else _NOT_SHOWN,
                    "state": unit.who.state,
                    "last": round(unit.who.last),
                    **({"now": now} if (now := say(unit.who.now)) else {}),
                },
                "parts": unit.parts,
                **details(unit),
                **({"held": holder(unit, unit.held)} if unit.held else {}),
            }
            for unit, name in zip(graph.units, names, strict=True)
        ],
        "links": [{"from": link.one, "to": link.other, "kind": link.kind, "why": say(link.why)} for link in graph.links],
        "waits": [
            {
                "id": wait.id,
                "asks": say(wait.asks, "A question in a conversation") if inside else "A question in a conversation",
                "since": round(wait.since),
                "answers": [*wait.answers],
                "link": wait.link,
            }
            for wait in graph.waits
        ],
    }


def one(graph: Graph, unit: Unit) -> Row:
    body = work(graph, inside=True)
    return {
        "unit": next(row for row in body["units"] if row["id"] == unit.id),
        "links": [link for link in body["links"] if unit.id in (link["from"], link["to"])],
        "over": [
            {"title": who.title, "link": who.link, "machine": who.machine, "state": who.state, "last": round(who.last), "at": at}
            for who, at in (graph.people[address] for address in unit.over)
        ],
    }


_BEFORE: Final = 40


def live(state: Path, graph: Graph, first: Collection[str] = ()) -> Row:
    found: Row = {"format": FORMAT, "made": round(graph.at)}
    every = running.All(state)
    for repo in sorted(graph.repos, key=lambda repo: (repo not in first, repo)):
        with suppress(HarnessError, OSError, ValueError):
            if not (runs := every.of(repo)) or not runs.tip:
                continue
            found |= {"version": runs.tip[:9], "commit": runs.tip}
            if not runs.sees:
                break
            last = next((one for one in reversed(live_runs.runs(paths.resolve(state_dir=str(state)), runs.repo)) if one.new == runs.tip and one.seen_at), None)
            if last:
                has, all_ = sum(at == runs.tip for at in last.places.values()), len(last.places) + len(last.away)
                found |= {"since": round(last.seen_at), "on": has, "of": all_}
                away = {"still has the version before": len(last.places) - has, "can't be seen right now": len(last.away)}
                found["rest"] = ", ".join(f"{n} {what}" for what, n in away.items() if n)
            break
    ahead = [unit for state_ in (GOING, READY, READING, REPAIR) for unit in graph.units if unit.state == state_]
    fine = public([*(unit.people for unit in ahead), *graph.titles.values(), *(name for name, _ in (*graph.before, *graph.unseen, *graph.back))])
    found["next"] = [
        {"name": fine[unit.people], "state": unit.state, "since": round(unit.since)}
        | ({"unsure": graph.unsure} if graph.unsure and unit.state == READY else {})
        for unit in ahead
        if unit.people in fine
    ]
    found |= {
        what: [{"name": fine[name], "at": round(at)} for name, at in its if name in fine]
        for what, its in (("unseen", graph.unseen), ("back", graph.back))
        if its
    }
    from harness_core import change_follow, ticket_writer

    changes: Row = ticket_writer.kept(state, change_follow.KEY).get(change_follow.KEY, {}) if graph.live_tips else {}
    found["before"] = [
        {"name": fine[name], "at": round(at)}
        | ({"says": says} if (says := fine.get(graph.titles.get(name, ""))) else {})
        | ({"url": url} if says and (url := change_follow.link(changes, graph.live_tips.get(name, ""))) else {})
        for name, at in graph.before
        if name in fine
    ][:_BEFORE]
    return found
