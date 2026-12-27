"""The graph of the work of a project: which pieces are open, who works on each, what it waits for, and what comes next and who does that.

Nobody keeps it. It is worked out each time from what is said and seen anyway: the lines on the desks, the hand-ins and their readings,
the steps in the records, which ticket a thread works on, which files each thread changes, and what stands on the main line. So a piece is
in it as soon as somebody begins it, and leaves it once it is live.

Each store is read once, and Git is asked once for each repository, however many pieces there are. Only a "needs" that a ticket states
holds something back. All other links are hints."""

import re
import time
from collections import Counter, defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime
from itertools import batched
from pathlib import Path
from typing import Any, Final, NamedTuple, cast

from harness_core import (
    colophon_tickets,
    desk,
    files,
    goes_on,
    neighbours,
    neighbours_list,
    older_git,
    parity,
    paths,
    readings,
    running,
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
"""The order in which a lead looks at them: first what stands still without them."""
ALIVE, QUIET, HANGS = "alive", "quiet", "stuck"
AFTER, NEEDS, SAME, PART = "after", "needs", "same files", "part of"
QUIET_S: Final = 600
"""Who has done nothing for so long and has no turn is quiet."""
OLD_S: Final = 43_200
"""Who has rested for so long without a word is only counted."""
HANDED_S: Final = 86_400
UNREAD_S: Final = 43_200
"""So long a hand-in that is nowhere on the line counts as open: with a verdict, and without one if its thread rests as well. After that
nobody goes on with it as it is, and it is only counted."""
_STANDS, _ENOUGH, _DAYS, _COMMITS = 0.5, 10, 30, 40
"""Of the lines that a piece has added so many stand on the main line if it has landed, whoever has put it together anew. Of 40 hand-ins of one
day those that had landed had 63 % and more, all others 9 % and less. A few lines are no proof, and of a long piece the last commits say it."""
_LINE: Final = 600
"""So many commits of the main line are looked through for when a piece got there."""
_BACK_S: Final = 14 * 86_400
"""So long after its hand-in it is still looked for when a piece came there."""
_BACK_LOOK_S: Final = 1.5
"""So long one look asks at most whether pieces were taken back about which nobody has asked yet."""
_UNSEEN, _BACK = "unseen", "taken back"
LINES: Final = 60
_LETTERS: Final = 90
_NAME: Final = 60
_KEYS, _NAMED = 200, 40
"""So many tickets are asked about at once, and of so many that wait it's named what for. Colophon takes 120 questions in a minute."""
_ASKS, _GROUPS, _TROUBLE = 8, 6, 5
"""So many questions, groups of resting threads and machines without news stand on one screen, and the rest is counted."""
_MOST: Final = 3
"""So many pieces that change the same place are named for each, those with the most in common first."""
_MODEL: Final = re.compile(r"\b(codex|claude|gemini|gpt|opus|sonnet|haiku|astra|fable|neon)\b", re.I)  # fmt: skip
_KEYED: Final = re.compile(rf"^{threads.TICKET.pattern}(?:\s*[·:,]\s*|\s+)(?=[^a-z\s])")
_BRACKET: Final = re.compile(r"\s*\([^()]*(?:\)|$)\s*$")


def _link(address: Address) -> str:
    return "t3-thread:" + f"//v2/{address[0]}/{address[1]}"


class Who(NamedTuple):
    address: Address
    title: str
    machine: str
    state: str
    last: float

    @property
    def link(self) -> str:
        return _link(self.address)


@dataclass
class Unit:
    """One piece that isn't finished. `by` is who does what comes `next`, and `why` what it waits for."""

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
    # Whether it is what its thread works on now. A thread can have handed in others before.
    now: bool = True
    # Whether its thread has just ended a turn and nobody has said why.
    rests: bool = False
    # Whether its thread is closed. Then nobody is on it.
    closed: bool = False
    # Which tickets have to be done before its own, in words.
    needs: str = ""
    parts: list[int] = field(default_factory=list[int])


class Link(NamedTuple):
    one: str
    other: str
    kind: str
    why: str = ""


class Wait(NamedTuple):
    """A question that only the person answers."""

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
    # What went live, or came onto the main line, since the day began here.
    live: list[tuple[str, float]] = field(default_factory=list[tuple[str, float]])
    # The same of all days that are known, the last one first.
    before: list[tuple[str, float]] = field(default_factory=list[tuple[str, float]])
    # What came onto the main line in the last two days: where nobody can say here whether it runs, and what was taken out again.
    unseen: list[tuple[str, float]] = field(default_factory=list[tuple[str, float]])
    back: list[tuple[str, float]] = field(default_factory=list[tuple[str, float]])
    # Why nobody can say right now which tickets have to wait for others.
    unsure: str = ""
    repos: set[str] = field(default_factory=set[str])
    # Threads that rest and have never said whether they are finished.
    silent: list[Who] = field(default_factory=list[Who])
    # Hand-ins of which nobody has said for long what became of them, and that aren't on the line.
    old: list[str] = field(default_factory=list[str])
    # Of whom nothing new is known right now.
    trouble: list[str] = field(default_factory=list[str])


class _Hand(NamedTuple):
    """The last commit that was handed in of a piece."""

    tip: str
    when: float


class _Piece(NamedTuple):
    """What a hand-in on the line consists of: its commits, the last one first, their files, and when it was handed in."""

    own: Sequence[str]
    files: set[str]
    handed: float


# ---- Which pieces there are ---------------------------------------------------------------------------------------------


class _Look:
    """One look at everything for one project."""

    def __init__(self, state: Path, world: desk.World, project: str, repos: Collection[str]) -> None:  # fmt: skip
        self.state, self.world, self.now = state, world, world.at
        self.project = project
        self.repos = {*repos} or {repo for who, title in world.projects.items() if title == project for repo in world.repos.get(who, ())}  # fmt: skip
        self.reads = readings.known(state, world, self.now)
        self.its = {who for who in world.projects if self._ours(who)}
        self.lead = self._lead()
        self.names = self._names()
        self.leading = {lead for who in self.its if (lead := who_hears.leads(world, who))}  # fmt: skip
        self.tickets = {(machine, id_): one for machine, (_, said) in world.tickets.items() for id_, one in said.get("threads", {}).items()}  # fmt: skip
        self.rests = {(machine, id_): (shift, one) for machine, (shift, said) in world.tickets.items() for id_, one in said.get("rests", {}).items()}  # fmt: skip
        self.says: dict[tuple[Address, str], tuple[float, str]] = {}
        self.hands: dict[tuple[Address, str], _Hand] = {}
        self.lines: dict[tuple[Address, str], desk.Line] = {}
        self.read: dict[tuple[Address, str], readings.Reading] = {}
        self.asks: defaultdict[Address, list[desk.Ask]] = defaultdict(list)
        self._collect()
        self.builds = {who for who, _ in self.hands}
        self.files = _files(state)
        # Who has changed something that isn't on the published line yet.
        self.holds = {threads.follow(world.moves, who) for (id_, _), by in (self.files.changes if self.files else {}).items() if id_ in self.repos for who in by}  # fmt: skip
        self.above: dict[str, list[str]] = {}
        # The commits of its own that each hand-in has, and where they are.
        self.own: dict[str, tuple[str, Path, list[str]]] = {}
        # Hand-ins that name what was the tip of the line before them: they bring no commit, and are done when somebody says so.
        self.bare: set[str] = set()
        # Commits that this machine doesn't have, so it can't see what became of them.
        self.missing: set[str] = set()
        self.closed: dict[Address, str] | None = None
        self.old: list[str] = []
        self.keys = {key for _, said in world.tickets.values() for key in said.get("keys", ())}  # fmt: skip
        self.landed: set[str] = set()
        # On the line, but not in what runs.
        self.goes: set[str] = set()
        # On the line where nobody can say here what runs.
        self.unseen: set[str] = set()
        # When each hand-in came onto the line, or ran if that is seen here.
        self.came: dict[str, float] = {}
        # What runs had it and has taken it out again.
        self.back: set[str] = set()
        # What went into a later hand-in of the same thread.
        self.went_in: set[str] = set()
        self._git()

    def _ours(self, who: Address) -> bool:
        theirs = {*self.world.repos.get(who, ())}
        if self.repos and theirs:
            return not self.repos.isdisjoint(theirs)
        return bool(self.project) and self.world.projects.get(who) == self.project

    def _lead(self) -> Address | None:
        """Who leads the project: whoever has said so, or else whoever most of its threads have their work from."""
        world = self.world
        for repo in sorted(self.repos):
            if (who := world.now((desk.PART, repo)))[0] != desk.PART:
                return who
        gave = Counter(lead for who in self.its if (lead := who_hears.leads(world, who)) in self.its)  # fmt: skip
        return next((who for who, _ in gave.most_common()), None)

    def _names(self) -> dict[Address, str]:
        """What each thread is called. Where several begin with the same word, or with nothing but their ticket, the next part of the
        title says which one it is."""
        titles = {who: self.world.titles.get(who, ("", 0.0))[0] for who in self.its}
        first = Counter(_name(title) for title in titles.values())
        found: dict[Address, str] = {}
        for who, title in titles.items():
            name, rest = _name(title), title.split(" · ")[1:]
            if rest and not goes_on.reads(title) and (first[name] > 1 or threads.TICKET.fullmatch(name)):  # fmt: skip
                more = threads.one_line(_BRACKET.sub("", rest[0]), _NAME)
                # A sentence that goes on in small letters is no name, unless nothing else tells them apart.
                if more and (first[name] > 1 or not more[0].islower()):
                    name = more[0].upper() + more[1:]
            found[who] = name or who[1][-8:]
        return found

    def how(self, address: Address) -> str:
        """How a thread is. Those that no list has any more are asked about once, all of them together."""
        if self.closed is None:
            some = {who for who, _ in self.hands} | {threads.follow(self.world.moves, one.reader) for one in self.reads.readings if one.reader[1]}  # fmt: skip
            self.closed = desk.closed(self.world, self.its | some)
        return self.closed[address] if address in self.closed else desk.state_of(self.world, address)  # fmt: skip

    def who(self, address: Address) -> Who:
        world = self.world
        title, seen = world.titles.get(address, ("", 0.0))
        state, last = self.how(address), max(world.last.get(address, 0.0), seen)  # fmt: skip
        kinds = {ask.kind for ask in self.asks.get(address, ())}
        hangs = state == "failed" or kinds & {desk.STUCK, desk.STOPPED, desk.LIMIT}
        works = state in desk.WORKS and state != threads.WAITS or state == "queued"
        how = HANGS if hangs else ALIVE if works or self.now - last < QUIET_S and state else QUIET  # fmt: skip
        if not last:
            # It is closed. What it said last is all that is known of it.
            last = max((line.when for (one, _), line in self.lines.items() if one == address), default=0.0)  # fmt: skip
        return Who(address, title, world.told.get(address[0], ("", 0.0))[0], how, last)

    def _collect(self) -> None:
        """Of each piece the last line, the last hand-in and its last reading, by who has it now."""
        world = self.world
        for line in world.lines:
            who = threads.follow(world.moves, line.sender)
            if line.sender[1].startswith(desk.NOTICED) or not self._works_here(who, line.lead):  # fmt: skip
                continue
            key = who, line.unit
            if key not in self.lines or self.lines[key].when < line.when:
                self.lines[key] = line
            if line.ready and line.tip:
                self._hand(key, line.tip, line.when)
        for one in self.reads.readings:
            who = threads.follow(world.moves, one.writer)
            if not self._works_here(who, one.lead, one.repo):
                continue
            key = who, one.unit
            self._hand(key, one.tip, one.when, first=True)
            last = self.read.get(key)
            if not last or (last.state == readings.VOID, last.when) <= (one.state == readings.VOID, one.when) and (one.state != readings.VOID or last.state == readings.VOID):  # fmt: skip
                self.read[key] = one
            elif last.state == readings.VOID and one.state != readings.VOID:
                self.read[key] = one
        for machine, (shift, said) in world.boards.items():
            for row in said.get("said", ()):
                key = threads.follow(world.moves, (machine, row["thread"])), row["unit"]
                if self.says.get(key, (0.0, ""))[0] < row["at"] + shift:
                    self.says[key] = row["at"] + shift, row["text"]
        for ask in world.asks:
            if world.open(ask) and ask.kind != desk.WENT:
                self.asks[threads.follow(world.moves, ask.sender)].append(ask)

    def _hand(self, key: tuple[Address, str], tip: str, when: float, *, first: bool = False) -> None:  # fmt: skip
        """`first` is for a reading, which begins after the hand-in: of the same commit the time of the hand-in counts."""
        last = self.hands.get(key)
        if not last or (last.tip != tip and last.when < when) or (last.tip == tip and not first):  # fmt: skip
            self.hands[key] = _Hand(tip, when)

    def _works_here(self, who: Address, lead: Address, repo: str = "") -> bool:
        if who in self.its:
            return True
        if who in self.world.projects:
            return False
        # A thread that is closed says no more where it worked. Its reading does, or else its lead does.
        return repo in self.repos if repo else self.world.now(lead) in {self.lead, *self.its}  # fmt: skip

    def _git(self) -> None:
        """What stands on the main line, and which commit lies on top of which. One round of questions for each repository."""
        hands = {key: hand for key, hand in self.hands.items() if self._recent(hand)}
        tips = {hand.tip for hand in hands.values()} | {line.tip for key, line in self.lines.items() if line.tip and key[0] in self.its}  # fmt: skip
        self.missing = {hand.tip for hand in hands.values()}
        every = running.All(self.state)
        for repo in sorted(self.repos):
            with suppress(HarnessError, OSError, ValueError):
                if not (runs := every.of(repo)) or not runs.line:
                    continue
                names = sorted(tips)
                full = dict(zip(names, who_has.commits_of(runs.repo, names), strict=True))  # fmt: skip
                there = {one for one in full.values() if one}
                self.missing -= {name for name, one in full.items() if one}
                was = _tips(runs.repo, runs.ref)
                self.bare |= {hand.tip for hand in hands.values() if was.get(full[hand.tip], hand.when) < hand.when}  # fmt: skip
                above = parity.outside(runs.repo, there, [runs.line]) if there else {}
                self.above |= above
                # Whoever hands in several pieces often puts the earlier ones anew into a later one.
                later = self._later(hands, full)
                own = self._own(there & above.keys())
                self.own |= {name: (repo, runs.repo, own[one]) for name, one in full.items() if one in own}  # fmt: skip
                pairs = {(part, new) for one, its in own.items() for new in (runs.line, *later.get(one, ())) for part in its if len(above[part]) < 2}  # fmt: skip
                has = self._asks_git(runs.repo, runs.line, pairs)
                # Where the project says how to see what runs, being on the line is only half the way.
                waits = parity.outside(runs.repo, there, [runs.tip]) if runs.sees and runs.tip and runs.tip != runs.line else {}  # fmt: skip
                landed: dict[str, list[str]] = {}
                for name, one in full.items():
                    if one and (one not in above or _stands(has, own[one], runs.line)):
                        self.landed.add(name)
                        landed[name] = own.get(one) or [one]
                        if runs.sees and not runs.tip:
                            self.unseen.add(name)
                        if one in waits and one not in above:
                            self.goes.add(name)
                    elif any(_stands(has, own.get(one, ()), new) for new in later.get(one, ())):  # fmt: skip
                        self.went_in.add(name)
                handed = {hand.tip: hand.when for hand in self.hands.values() if hand.tip in landed and self.now - hand.when < _BACK_S}  # fmt: skip
                its = older_git.files_of(runs.repo, {part for name in handed for part in landed[name]})  # fmt: skip
                pieces = {name: _Piece(landed[name], {path for part in landed[name] for path in its.get(part, ())}, when) for name, when in handed.items()}  # fmt: skip
                self.came |= _came(runs, was, pieces)
                self.back |= self._taken(runs, pieces)

    def _taken(self, runs: running.Runs, pieces: Mapping[str, _Piece]) -> set[str]:
        """Which of these what runs has taken out again. To compare one takes Git up to three seconds. So what was said of it stays, of a later
        version only what is new is asked, and of those that nobody has asked about yet a few in each look, the newest first."""
        file = self.state / "graph" / "back.json"
        try:
            kept: Row = cast(Row, files.read_state(file)).get(str(runs.repo), {})
            version, said = str(kept.get("version", "")), cast(dict[str, bool], kept.get("said", {}))  # fmt: skip
        except HarnessError, AttributeError:
            version, said = "", dict[str, bool]()
        now: dict[str, bool] = {}
        until = time.monotonic() + _BACK_LOOK_S
        for one in (
            sorted(pieces.values(), key=lambda one: -one.handed) if runs.tip else ()
        ):
            commit = one.own[0]
            was = said.get(commit)
            if was is None:
                # It can only have been this where somebody has taken something out of the same files.
                touched = any(running.took_out(runs, path) for path in one.files)
                if touched and time.monotonic() > until:
                    continue
                now[commit] = touched and running.taken_back(runs.repo, commit, runs.tip)  # fmt: skip
            elif version == runs.tip:
                now[commit] = was
            else:
                now[commit] = running.taken_back(runs.repo, commit, runs.tip, "" if was else version)  # fmt: skip
        if now != said or version != runs.tip:

            def keep(before: Any) -> Any:
                return {**cast(Row, before or {}), str(runs.repo): {"version": runs.tip, "said": now}}  # fmt: skip

            with suppress(HarnessError, OSError):
                files.ensure_private_dir(file.parent, base=self.state)
                files.update_state(file, keep)
        return {name for name, one in pieces.items() if now.get(one.own[0])}

    def _asks_git(self, repo: Path, line: str, pairs: Collection[tuple[str, str]]) -> dict[tuple[str, str], tuple[int, int]]:  # fmt: skip
        """What `stands_there` says of two commits holds as long as there are commits, so Git is asked for the new ones only. A look that
        comes every minute would compare thousands of lines each time otherwise."""
        file = self.state / "graph" / "stands.json"
        try:
            known: Row = cast(Row, files.read_state(file)).get(line, {})
        except HarnessError, AttributeError:
            known = {}
        new = [(one, other) for one, other in pairs if f"{one} {other}" not in known]
        if new:
            out = older_git.deleted(repo, line, _DAYS)
            has = older_git.stands_there(repo, new, without=out)
            known |= {f"{one} {other}": [*has.get((one, other), (0, 0))] for one, other in new}  # fmt: skip

            def keep(before: Any) -> Any:
                # One line for each repository. An older one is asked for by nobody any more.
                kept = cast(dict[str, Row], before or {})
                last = {name: row for name, row in kept.items() if row.get("repo") != str(repo)}  # fmt: skip
                return {**last, line: {**known, "repo": str(repo)}}

            # The graph is right without it, only later.
            with suppress(HarnessError, OSError):
                files.ensure_private_dir(file.parent, base=self.state)
                files.update_state(file, keep)
        return {(one, other): (known[f"{one} {other}"][0], known[f"{one} {other}"][1]) for one, other in pairs}  # fmt: skip

    def _later(self, hands: Mapping[tuple[Address, str], _Hand], full: Mapping[str, str]) -> dict[str, set[str]]:  # fmt: skip
        """Of each hand-in the later ones of the same thread."""
        its: defaultdict[Address, list[_Hand]] = defaultdict(list)
        for (who, _), hand in sorted(hands.items(), key=lambda one: one[1].when):
            if full[hand.tip]:
                its[who].append(hand)
        return {full[one.tip]: {full[new.tip] for new in some[n + 1 :]} - {full[one.tip]} for some in its.values() for n, one in enumerate(some)}  # fmt: skip

    def _own(self, tips: Collection[str]) -> dict[str, list[str]]:
        """The commits of each piece, the last ones first. What another piece reaches too is a base that both stand on, or the piece below,
        and not its own. Only where the other one stands on top of it, it is."""
        under = {tip: {tip, *self._below(tip)} for tip in tips}
        by: defaultdict[str, set[str]] = defaultdict(set)
        for tip, commits in under.items():
            for commit in commits:
                by[commit].add(tip)
        # `above` has the newest first.
        order = {commit: n for n, commit in enumerate(self.above)}
        found: dict[str, list[str]] = {}
        for tip, commits in under.items():
            found[tip] = sorted((one for one in commits if by[one] <= by[tip]), key=lambda one: order.get(one, -1))[:_COMMITS]  # fmt: skip
        return found

    def _recent(self, hand: _Hand) -> bool:
        return self.now - hand.when < HANDED_S

    # ---- What each of them does -----------------------------------------------------------------------------------------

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
        """A title can be about readers. Whoever has handed something in or keeps a record of steps builds it."""
        its = self.tickets.get(who)
        builds = who in self.builds or bool(its and its["steps"] and not its["helps"])
        return not builds and goes_on.reads(self.world.titles.get(who, ("", 0))[0])

    def _finished(self, key: tuple[Address, str]) -> tuple[float, str]:
        """Since when a hand-in is live or dealt with by its lead, and which of these. Nothing for one that is on the line and doesn't run."""
        line, hand = self.lines.get(key), self.hands[key]
        mark = self.world.mark(line.key) if line else None
        taken = bool(line and mark and mark.over >= line.at)
        if hand.tip in self.back:
            return self.came.get(hand.tip, hand.when), _BACK
        if mark and taken and mark.said == desk.LIVE:
            return mark.first or mark.over, desk.LIVE
        if self._goes(key):
            return 0.0, ""
        if hand.tip in self.landed and not (hand.tip in self.bare and line and line.ready):  # fmt: skip
            return self.came.get(hand.tip, hand.when), _UNSEEN if hand.tip in self.unseen else desk.LIVE  # fmt: skip
        if mark and taken and line and line.ready:
            return mark.first or mark.over, ""
        return 0.0, ""

    def _goes(self, key: tuple[Address, str]) -> bool:
        line, hand = self.lines.get(key), self.hands[key]
        mark = self.world.mark(line.key) if line else None
        said = bool(line and mark and mark.over >= line.at and mark.said == desk.LANDED)
        return hand.tip in self.goes or said and hand.tip not in self.landed

    def _of(self, address: Address) -> list[Unit]:
        """The pieces of one thread: what it works on now, and what it has handed in and isn't live yet."""
        who = self.who(address)
        # A helper that has done its task is over. What it has handed in isn't.
        open_ = address in self.world.states and address not in self.world.done
        name = self.names.get(address, "")
        mine = {unit: hand for (one, unit), hand in self.hands.items() if one == address}  # fmt: skip
        left = {unit: hand for unit, hand in mine.items() if hand.tip not in self.went_in and not self._finished((address, unit))[0]}  # fmt: skip
        waiting = {unit: hand for unit, hand in left.items() if self._open((address, unit), hand, who)}  # fmt: skip
        self.old += [unit for unit, hand in left.items() if unit not in waiting and self.now - hand.when < desk.KEPT_S]  # fmt: skip
        found: list[Unit] = []
        taken = set[str]()
        # The newest first. What lies under a newer one of the same thread went into it, and so did the same commit under another name.
        for unit, hand in sorted(waiting.items(), key=lambda one: -one[1].when):
            if hand.tip not in taken:
                taken |= {hand.tip, *self._below(hand.tip)}
                found.append(self._handed(who, unit, hand, open_))
        if not open_ or any(one.state in (REPAIR, STUCK) for one in found):
            # It repairs what came back, and that stands there already.
            return found
        lines = [line for (one, unit), line in self.lines.items() if one == address and unit not in waiting]  # fmt: skip
        line = max(lines, key=lambda one: one.when, default=None)
        handed = max((hand.when for hand in mine.values()), default=0.0)
        # Whoever is still at it a while after they have handed something in has begun something else, also within one long turn.
        began = max(self.world.began.get(address, 0.0), who.last - QUIET_S)
        state = self.how(address)
        works = state in desk.WORKS or state == "queued"
        # Whoever has handed something in and rests has nothing else in hand, unless they have said something else since.
        if mine and not (line and line.when > handed) and not (works and began > handed):  # fmt: skip
            return found
        if not works and not self._speaks(line, address, bool(mine)):
            return found
        titled = desk.unit_of(self.world.titles.get(address, ("", 0.0))[0])
        if line and line.when > handed and line.unit not in (name, titled) and address not in self.leading:  # fmt: skip
            name = line.unit if not threads.TICKET.fullmatch(line.unit) else name
        if all(one.name != _plain(name) for one in found):
            found.insert(0, self._works(who, name, line))
        return found

    def _speaks(self, line: desk.Line | None, address: Address, handed: bool) -> bool:
        """Whether something is still in hand of a thread that rests: it has asked, its last word lies unread on the desk, a step of its
        record is open, or it has changed what isn't on the line yet."""
        its = self.tickets.get(address)
        steps = its["steps"] if its and not its["helps"] else ()
        if self.asks.get(address) or line and self.world.mark(line.key).over < line.at:
            return True
        if any(not done for _, done in steps) or address in self.holds and not handed:
            return True
        # Nobody knows of a thread that has never said anything whether it is finished, unless it has only just come to rest.
        return not line and not handed and self.now - self.world.last.get(address, 0.0) < OLD_S  # fmt: skip

    def _open(self, key: tuple[Address, str], hand: _Hand, who: Who) -> bool:
        """Whether somebody still goes on with a hand-in that is nowhere on the line."""
        read, age = self.reads.of(hand.tip), self.now - hand.when
        said = bool(read) and read.state != readings.VOID
        return age < (HANDED_S if said or who.state == ALIVE else UNREAD_S)

    def _below(self, tip: str) -> set[str]:
        """The commits under this one that aren't on the main line."""
        found, todo = set[str](), [tip]
        while todo:
            for parent in self.above.get(todo.pop(), ()):
                if parent in self.above and parent not in found:
                    found.add(parent)
                    todo.append(parent)
        return found

    def _unit(self, who: Who, name: str, line: desk.Line | None) -> Unit:
        title = self.world.titles.get(who.address, ("", 0.0))[0]
        said = self.says.get((who.address, name), (0.0, ""))[1]
        its = self.tickets.get(who.address)
        own, titled = (next((one for one in threads.TICKET.findall(text) if one.rpartition("-")[0] in self.keys), "") for text in (name, title))  # fmt: skip
        key = own or (its["ticket"] if its else "") or titled
        lead = who_hears.leads(self.world, who.address) or (self.world.now(line.lead) if line else None)  # fmt: skip
        return Unit(
            id=desk.key(who.address[1], name),
            # Who hands in under the number of the ticket has said no name.
            name=_plain(
                self.names.get(who.address, name)
                if threads.TICKET.fullmatch(name)
                else name
            ),
            who=who,
            says=said or _does(title),
            ticket=key,
            lead=lead,
            tip=line.tip if line else "",
        )

    def called(self, address: Address | None) -> str:
        """Somebody in a sentence of ours."""
        if not address or not address[1]:
            return "the person"
        return "its lead" if address == self.lead else self.names.get(address, "its lead")  # fmt: skip

    def _handed(self, who: Who, unit: str, hand: _Hand, open_: bool) -> Unit:
        """What became of a hand-in, and what comes next."""
        one = self._unit(who, unit, self.lines.get((who.address, unit)))
        one.tip, one.since, one.now, one.closed = hand.tip, hand.when, False, not open_
        read = self.reads.of(hand.tip) or self.read.get((who.address, unit))
        lead = one.lead or self.lead
        if read and read.tip != hand.tip:
            read = None
        one.round = read.round if read else 0
        if self._goes((who.address, unit)):
            one.state, one.next, one.by = GOING, "goes live by itself", "the harness"
            return one
        if read and read.state == readings.OPEN:
            reader = self.world.now(read.reader) if read.reader[1] else None
            works = reader and self.how(reader) in desk.WORKS
            one.state, one.since = READING, read.began or read.when
            one.next, one.by = "the verdict", f"its reader, {read.model}" if read.model else "its reader"  # fmt: skip
            one.why = "" if works else "its reader isn't at work right now" if reader else "its reader hasn't begun"  # fmt: skip
        elif read and read.state == readings.FIX:
            one.state, one.since = REPAIR, read.when
            what = f"repairs {read.counted()}, then hands it in for round {read.round + 1}"  # fmt: skip
            one.next, one.by = what, one.name if open_ else self.called(lead)
            if not open_:
                one.why = "whoever wrote it is closed, so somebody has to take it up"
            elif who.state != ALIVE:
                one.why = "nobody is at it right now"
        elif read and read.state == readings.GO:
            one.state, one.since = READY, read.when
            one.next, one.by = "lands on the main line", self.called(lead)
        else:
            plan = self.reads.plan(self.world.now(lead), unit) if lead else None
            if plan and not plan.target and not plan.joined:
                one.state, one.next, one.by = READY, "lands on the main line, nobody has to read it", self.called(lead)  # fmt: skip
            elif not plan and not read and hand.tip not in self.reads.waits:
                # Nobody has named a reader there, so whoever gave the work looks at it.
                one.state, one.next, one.by = WAITS, "is read and taken in", self.called(lead)  # fmt: skip
                one.why = "it is handed in"
            else:
                stop = self.reads.stopped(self.world.now(lead), unit) if lead else None
                why = "readers are stopped" if stop else self.reads.waits.get(hand.tip, "") or (read.why if read else "")  # fmt: skip
                one.state, one.next, one.by = WAITS, "a reader begins", "the harness"
                one.why = threads.one_line(why, _LETTERS) or "no reader has it yet"
        return self._asked(one, self.asks.get(who.address, ()), only=unit)

    def _works(self, who: Who, name: str, line: desk.Line | None) -> Unit:
        """What a thread has in hand now."""
        one = self._unit(who, name, line)
        its = self.tickets.get(who.address)
        begun = [at for at in (its["since"] if its else 0.0, self.world.noted.get(who.address, 0.0)) if at]  # fmt: skip
        one.since = min(begun, default=0.0) or self.world.began.get(who.address, 0.0) or who.last  # fmt: skip
        steps: Sequence[tuple[str, bool]] = [(text, bool(done)) for text, done in its["steps"]] if its else ()  # fmt: skip
        ahead = next((text for text, done in steps if not done), "")
        state = self.how(who.address)
        one.by = one.name
        if ahead:
            number = next(n for n, (_, done) in enumerate(steps, 1) if not done)
            one.next = f"step {number} of {len(steps)}: {threads.one_line(ahead, _LETTERS)}"  # fmt: skip
        else:
            # Not everybody hands in. Many end their turn with a word to their lead.
            one.next = "hands it in or reports"
        shift, rest = self.rests.get(who.address, (0.0, None))
        works = state in desk.WORKS and state != threads.WAITS or state == "queued"
        if state == threads.WAITS:
            one.state, one.why = WAITS, "a question or a click in its conversation"
            one.next, one.by = "an answer", "the person"
        elif works:
            pass
        elif rest and rest["until"] and rest["until"] + shift > self.now:
            one.state, one.why = WAITS, f"rests until {desk.clock(rest['until'] + shift)}"  # fmt: skip
        elif state in threads.BY_HAND or rest and rest["at"]:
            by = rest["by"] if rest else ""
            whom = "the person" if by == threads.PERSON else self.called(self.world.now(neighbours.address(by))) if by and by != threads.AGENT else "somebody"  # fmt: skip
            reason = f": {threads.one_line(rest['why'], _LETTERS)}" if rest and rest["why"] else ""  # fmt: skip
            one.state, one.why = WAITS, f"{whom} has stopped it{reason}"
            one.next, one.by = "goes on, or is closed", self.called(one.lead or self.lead)  # fmt: skip
        else:
            one.state, one.since = WAITS, who.last
            one.why = "it rests"
            one.next, one.by = f"goes on with {one.next}" if ahead else "goes on, or is closed", self.called(one.lead or self.lead)  # fmt: skip
            one.rests = True
        return self._asked(one, self.asks.get(who.address, ()))

    def _asked(self, one: Unit, asks: Iterable[desk.Ask], only: str = "") -> Unit:
        """What its thread has asked, or why it has stopped, goes before all else."""
        for ask in sorted(asks, key=lambda x: x.when, reverse=True):
            if ask.kind == desk.RESTS and one.rests:
                one.why = (
                    f"it rests, and said last: {threads.one_line(ask.text, _LETTERS)}"
                )
            if ask.kind == desk.RESTS or only and ask.unit != only:
                continue
            to = self.called(self.world.now(ask.lead) if ask.lead[1] else one.lead or self.lead)  # fmt: skip
            text = threads.one_line(ask.text, _LETTERS)
            one.rests = False
            if ask.kind == desk.WORD:
                one.why = f"asks {to}: {text}"
                if one.state == WAITS or one.who.state != ALIVE:
                    one.state, one.next, one.by = WAITS, "an answer", to
            elif ask.kind == desk.DONT:
                one.why = one.why or f"says don't: {text}"
            elif ask.kind == desk.LIMIT:
                itself = ask.meanwhile == desk.ITSELF
                one.state, one.why = STUCK, f"its account is empty: {text}"
                one.next, one.by = ("goes on by itself", "the harness") if itself else ("goes on with another provider, or once there is room", to)  # fmt: skip
            else:
                one.state, one.why, one.since = STUCK, text, ask.when
                one.next, one.by = "gets it going again", to
        return one


def _tips(repo: Path, ref: str) -> dict[str, float]:
    """Since when each commit was the tip of the line, as far back as Git's own log of it goes here."""
    log = parity.read(repo, "log", "-g", "-n", "200", "--date=unix", "--format=%H%x00%gd", ref, "--")  # fmt: skip
    rows = [row.split("\0") for row in log.decode(errors="replace").splitlines() if "@{" in row]  # fmt: skip
    # The newest stands first, so the first time is the one that stays.
    return {oid: float(when.rpartition("@{")[2].rstrip("}")) for oid, when in rows}


def _came(runs: running.Runs, was: Mapping[str, float], pieces: Mapping[str, _Piece]) -> dict[str, float]:  # fmt: skip
    """When each of these pieces came onto the line: with the first commit there after its hand-in that has half of its files or more, whoever
    has put it together. By the log of the line if that goes back so far, which says when it got there and not when it was written. Where the
    project says how to see what runs, it is when the first version with it was seen running."""
    if not pieces:
        return {}
    rows = older_git.line_of(runs.repo, runs.line, _LINE)
    at = {commit: n for n, (commit, *_) in enumerate(rows)}
    moves = [(at[tip], when) for tip, when in was.items() if tip in at]
    ran = [(at[tip], when) for tip, when in runs.versions if tip in at]
    found: dict[str, float] = {}
    for name, one in pieces.items():
        after = [(len(one.files & paths_), n) for n, (commit, when, paths_) in enumerate(rows) if commit in one.own or when >= one.handed]  # fmt: skip
        most = max(after, default=(0, 0))[0]
        if most:
            n = max(n for has, n in after if 2 * has >= min(len(one.files), 2 * most))
            there = min((when for tip, when in moves if tip <= n), default=rows[n][1])
            found[name] = max(there, one.handed, min((when for tip, when in ran if tip <= n), default=0.0))  # fmt: skip
    return found


def _stands(has: Mapping[tuple[str, str], tuple[int, int]], own: Iterable[str], there: str) -> bool:  # fmt: skip
    """Whether these commits stand in a later one although it has others in their place."""
    its = [has[one, there] for one in own if (one, there) in has]
    many = sum(n for _, n in its)
    return many >= _ENOUGH and sum(n for n, _ in its) >= _STANDS * many


def _name(unit: str) -> str:
    """The name of a piece without the ticket behind it, which stands above it anyway. T3 cuts a long title, sometimes in the bracket."""
    return _plain(desk.unit_of(unit))


def _plain(unit: str) -> str:
    """The same of a unit as its thread has named it, where a ticket in front goes as well if anything stands behind it."""
    name = _BRACKET.sub("", unit)
    return threads.one_line(_KEYED.sub("", name) or name, _NAME)


def _does(title: str) -> str:
    """What a title says the piece does: its second part, without the ticket and the model."""
    parts_ = [one for one in title.split(" · ")[1:] if not _MODEL.search(one)]
    return threads.one_line(_BRACKET.sub("", parts_[0]) if parts_ else "", 160)


# ---- How they hang together ---------------------------------------------------------------------------------------------


def _files(state: Path) -> neighbours_list.World | None:
    with suppress(*neighbours.broken()), neighbours.opened(state) as db:
        return neighbours_list.active(db) if db else None
    return None


def _links(look: _Look, units: Sequence[Unit]) -> list[Link]:
    found: list[Link] = []
    now = {unit.who.address: unit for unit in reversed(units)}
    of = {unit.tip: unit for unit in units if unit.tip}
    for unit in units:
        if unit.lead in now and unit.lead != unit.who.address:
            found.append(Link(unit.id, now[unit.lead].id, PART, "it has its work from there"))  # fmt: skip
        below = [of[tip] for tip in look._below(unit.tip) & of.keys() if of[tip].who.address != unit.who.address]  # pyright: ignore[reportPrivateUsage]  # fmt: skip
        # Of those that lie under each other only the nearest one.
        under = {one.id for other in below for one in below if one.tip in look._below(other.tip)}  # pyright: ignore[reportPrivateUsage]  # fmt: skip
        found += [Link(unit.id, one.id, AFTER, "it has its commits") for one in below if one.id not in under]  # fmt: skip
    if look.files:
        found += _same(look, look.files, now)
    return found


def _same(
    look: _Look, all_: neighbours_list.World, now: Mapping[Address, Unit]
) -> list[Link]:
    """Who changes the same place. What many change is a large screen or a list for everybody and says nothing, and so does a small part of
    what two change (`neighbours_list` has counted both). Of the rest those that share the most."""
    size: Counter[Address] = Counter()
    both: defaultdict[tuple[Address, Address], list[tuple[int, str]]] = defaultdict(list)  # fmt: skip
    for (id_, path), by in all_.changes.items():
        if id_ not in look.repos:
            continue
        its = {threads.follow(look.world.moves, who): {place for place in places if place} for who, places in by.items()}  # fmt: skip
        its = {who: places for who, places in its.items() if who in now}
        size.update({who: len(places) or 1 for who, places in its.items()})
        crowd = {place for place, n in Counter(place for places in its.values() for place in places).items() if n > neighbours_list.FEW}  # fmt: skip
        people, name = sorted(its), path.rpartition("/")[2]
        for n, one in enumerate(people):
            for other in people[n + 1 :]:
                same = sorted(its[one] & its[other] - crowd)
                if same:
                    more = f" and {len(same) - 2} more" if len(same) > 2 else ""
                    both[one, other].append((len(same), f"{name} ({', '.join(same[:2])}{more})"))  # fmt: skip
                elif len(people) <= neighbours_list.FEW and not (its[one] and its[other]):  # fmt: skip
                    both[one, other].append((1, name))
    much = {pair: sum(n for n, _ in where) for pair, where in both.items()}
    much = {(one, other): n for (one, other), n in much.items() if n >= neighbours_list.SMALL * min(size[one], size[other])}  # fmt: skip
    best: defaultdict[Address, list[tuple[Address, Address]]] = defaultdict(list)
    for pair in sorted(much, key=lambda pair: -much[pair]):
        for who in pair:
            best[who].append(pair)
    found: list[Link] = []
    for one, other in much:
        # Only what is among the first of both, so a piece that touches everything doesn't stand at each of the others.
        if all((one, other) in best[who][:_MOST] for who in (one, other)):
            where = [text for _, text in sorted(both[one, other], reverse=True)]
            more = f" and {len(where) - 3} more files" if len(where) > 3 else ""
            found.append(Link(now[one].id, now[other].id, SAME, ", ".join(where[:3]) + more))  # fmt: skip
    return found


def _where(look: _Look, units: Sequence[Unit], of: Mapping[tuple[str, str], int]) -> None:  # fmt: skip
    """In which parts of the program each piece is, first the one that has most of its files (`of`: the part of each file). What isn't
    published yet says it, and of a piece that was handed in its own commits."""
    found: defaultdict[str, Counter[int]] = defaultdict(Counter)
    now = {unit.who.address: unit.id for unit in units if unit.now}
    for place, by in look.files.changes.items() if look.files else ():
        if (part := of.get(place)) is not None:
            for who in {now[one] for who in by if (one := threads.follow(look.world.moves, who)) in now}:  # fmt: skip
                found[who][part] += 1
    commits: defaultdict[tuple[str, Path], defaultdict[str, set[str]]] = defaultdict(lambda: defaultdict(set))  # fmt: skip
    for unit in units:
        if its := look.own.get(unit.tip):
            for commit in its[2]:
                commits[its[0], its[1]][commit].add(unit.id)
    for (repo, folder), whose in commits.items():
        # harness: allow-loop-io one question for each of the few repositories of a project
        with suppress(HarnessError, OSError):
            for commit, paths_ in older_git.files_of(folder, whose).items():
                for path in paths_:
                    if (part := of.get((repo, path))) is not None:
                        for id_ in whose[commit]:
                            found[id_][part] += 1
    for unit in units:
        unit.parts = [part for part, _ in found[unit.id].most_common(_MOST)]


def _today(now: float) -> float:
    return datetime.fromtimestamp(now).astimezone().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()  # fmt: skip


def held_back(graph: Graph, needed: Mapping[str, Sequence[str]]) -> None:
    """The one link that holds something back: `needed` has each ticket that waits for others, and which ones aren't done yet."""
    of: defaultdict[str, list[Unit]] = defaultdict(list)
    for unit in graph.units:
        of[unit.ticket].append(unit)
    for key, first in needed.items():
        for unit in of.get(key, ()):
            its = [
                one for other in first for one in of.get(other, ()) if one is not unit
            ]
            graph.links += [Link(unit.id, one.id, NEEDS, f"{key} says that {one.ticket} comes first") for one in its]  # fmt: skip
            unit.needs = f"needs {' and '.join(first) or 'another ticket'} first"
            idle = [other for other in first if other not in of]
            why = unit.needs + (f", and nobody works on {', '.join(idle)} here" if idle else "")  # fmt: skip
            unit.why = f"{why} · {unit.why}" if unit.why else why
            if unit.state == READY:
                # Who puts it on the line stays the same.
                unit.state, unit.next = WAITS, f"lands once {' and '.join(first) or 'the other ticket'} is done"  # fmt: skip


def look(state: Path, project: str = "", repos: Collection[str] = (), of: Mapping[tuple[str, str], int] | None = None, world: desk.World | None = None) -> Graph:  # fmt: skip
    """The graph as it stands now. With `repos` the project of these repositories, else the one that is called so in T3. Who has the map of the
    program gives the part of each file along (`of`), and then each piece says where it is."""
    world = world or desk.world(state, threads.machine())
    its = _Look(state, world, project, repos)
    named = Counter(world.projects[who] for who in its.its)
    graph = Graph(project or next((name for name, _ in named.most_common(1)), ""), world.at)  # fmt: skip
    units = its.units()
    # Whoever has rested for a day and never handed anything in is no open piece that anybody could go on with.
    quiet = [unit for unit in units if unit.now and unit.rests and world.at - unit.who.last > OLD_S]  # fmt: skip
    graph.silent = [unit.who for unit in quiet]
    graph.units = [unit for unit in units if unit not in quiet]
    graph.old = sorted({*its.old})
    graph.links = _links(its, graph.units)
    if of:
        _where(its, graph.units, of)
    _inherit(graph)
    _helpers(graph)
    graph.lead = its.who(its.lead) if its.lead else None
    begins, told = _today(world.at), dict[str, float]()
    for key in its.lines:
        when, how = its._finished(key) if key in its.hands else (0.0, "")  # pyright: ignore[reportPrivateUsage]  # fmt: skip
        if how == desk.LIVE:
            told[key[1]] = max(when, told.get(key[1], 0.0))
        elif how and world.at - when < OLD_S * 4:
            (graph.unseen if how == _UNSEEN else graph.back).append((key[1], when))
    graph.before = sorted(told.items(), key=lambda one: -one[1])
    graph.live = [(name, at) for name, at in graph.before if at >= begins]
    graph.repos = its.repos
    graph.waits = [Wait(f"matter:{one.id}", one.title, one.at, _link((world.here, one.thread))) for one in words.waiting(state, graph.project, world.at)]  # fmt: skip
    for row in words.elsewhere(state, "", graph.project):
        if row["waits"]:
            many = f"{row['waits']} question{'s' if row['waits'] > 1 else ''}"
            graph.waits.append(Wait(f"words:{row['thread']}", f"{many} of the list of {desk.unit_of(row['called']) or 'their lead'} on {row['name']}: `harness desk open` there", 0, _link((row["machine"], row["thread"]))))  # fmt: skip
    for unit in graph.units:
        if unit.by == "the person":
            graph.waits.append(Wait(unit.id, f"{unit.name} waits for {unit.why}", unit.since, unit.who.link))  # fmt: skip
    if world.trouble:
        graph.trouble.append(world.trouble)
    if graph.unseen:
        graph.trouble.append(f"On the main line in the last two days, and nobody can say on this machine whether it runs: {_some([name for name, _ in graph.unseen], 8)}")  # fmt: skip
    if graph.back:
        graph.trouble.append(f"Was live and was taken back: {_some([name for name, _ in graph.back], 8)}")  # fmt: skip
    if missing := [unit.name for unit in graph.units if not unit.now and unit.tip in its.missing]:  # fmt: skip
        graph.trouble.append(f"Whether these have landed can't be seen on this machine, it doesn't have their commits: {_some(missing, 8)}")  # fmt: skip
    machines = {unit.who.address[0] for unit in graph.units}
    graph.trouble += [f"{world.told.get(one, (one,))[0]}: {why}" for one in sorted(machines) if (why := world.machines.get(one))]  # fmt: skip
    return graph


def _tickets(keys: Collection[str], names: bool) -> tuple[dict[str, str], dict[str, list[str]], str]:  # fmt: skip
    """What these tickets are called, which of them wait for others that aren't done, and why Colophon doesn't say it if it doesn't. One
    question each for `_KEYS` tickets, and one more for each that waits, to say what for."""
    good = [key for key in sorted(keys) if colophon_tickets.PROJECT_KEY_RE.fullmatch(key.rpartition("-")[0])]  # fmt: skip
    those = [f"key IN ({', '.join(some)})" for some in batched(good, _KEYS)]

    def asks(what: str) -> list[Row]:
        return colophon_tickets.call(["issue", "list", what, "--all", "--json"], timeout=8) or []  # fmt: skip

    def first(key: str) -> list[str]:
        links: Row = colophon_tickets.call(["issue", "view", key, "--json"], timeout=8)["links"]  # fmt: skip
        its = [str(one["issue"]["key"]) for one in links["items"] if (one["type"], one["direction"]) == ("blocks", "inward") and one["issue"].get("status_category") != "done"]  # fmt: skip
        # Colophon gives the first fifty links along. What the others are nobody can ask for here.
        return [*its, *["other tickets"] * bool(its and links.get("next"))]

    called: dict[str, str] = {}
    needed: dict[str, list[str]] = {}
    faults = (HarnessError, LookupError, TypeError, OSError)
    why = ""
    with ThreadPoolExecutor(8) as pool:
        named = [pool.submit(asks, these) for these in those if names]
        held = [pool.submit(asks, f"{these} AND blocked()") for these in those]
        for one in named:
            # Without an answer their keys have to do.
            with suppress(*faults):
                called |= {str(row["key"]): threads.one_line(row["summary"], 80) for row in one.result()}  # fmt: skip
        for one in held:
            try:
                needed |= {str(row["key"]): [] for row in one.result() if row["status_category"] != "done"}  # fmt: skip
            except faults:
                why = "Colophon doesn't say right now which tickets have to wait for others"  # fmt: skip
        # That a ticket waits is certain. What for is only named.
        for key, one in [(key, pool.submit(first, key)) for key in [*needed][:_NAMED]]:
            with suppress(*faults):
                needed[key] = one.result()
    return called, needed, why


def whole(state: Path, project: str, repos: Collection[str], of: Mapping[tuple[str, str], int] | None = None, world: desk.World | None = None, *, names: bool = False) -> tuple[Graph, dict[str, str]]:  # fmt: skip
    """The graph with what the tickets say of each other, and with `names` what they are called."""
    graph = look(state, project, repos, of, world)
    called, needed, why = _tickets({unit.ticket for unit in graph.units if unit.ticket}, names)  # fmt: skip
    if why:
        graph.unsure = why
        graph.trouble.append(why)
        for unit in graph.units:
            if unit.state == READY and unit.ticket:
                unit.why = f"whether {unit.ticket} has to wait for another ticket can't be seen right now"  # fmt: skip
    held_back(graph, needed)
    return graph, called


def _some(names: Sequence[str], most: int) -> str:
    return ", ".join(names[:most]) + (f" and {len(names) - most} more" if len(names) > most else "")  # fmt: skip


def _inherit(graph: Graph) -> None:
    """A helper's piece belongs to the ticket of the piece that it is a part of."""
    of = {link.one: link.other for link in graph.links if link.kind == PART}
    units = {unit.id: unit for unit in graph.units}
    for unit in graph.units:
        seen, one = {unit.id}, unit
        while not one.ticket and (up := of.get(one.id)) and up not in seen:
            seen.add(up)
            one = units[up]
        unit.ticket = one.ticket


def _helpers(graph: Graph) -> None:
    """Whoever rests while their helpers work waits for them, and nobody has to do anything."""
    units = {unit.id: unit for unit in graph.units}
    helps: defaultdict[str, list[str]] = defaultdict(list)
    for link in graph.links:
        if link.kind == PART and units[link.one].who.state == ALIVE:
            helps[link.other].append(units[link.one].name)
    for id_, names in helps.items():
        unit = units[id_]
        if unit.rests:
            unit.state, unit.next, unit.by = WAITS, "goes on once they are back", unit.name  # fmt: skip
            unit.rests = False
            unit.why = f"its helpers work: {', '.join(names[:3])}" + (f" and {len(names) - 3} more" if len(names) > 3 else "")  # fmt: skip


# ---- In words -----------------------------------------------------------------------------------------------------------


_IS: Final = {
    **{WAITS: "waits", BUILDING: "is being built", READING: "is being read"},
    **{REPAIR: "is being repaired", READY: "is ready", GOING: "is going live", STUCK: "is stuck"},
}  # fmt: skip


def _rank(unit: Unit) -> tuple[int, bool, float]:
    return STATES.index(unit.state), unit.rests, -unit.since


def lines(graph: Graph, tickets: Mapping[str, str], most: int = LINES) -> list[str]:
    """One screen: first what waits for the person, then each piece under its ticket, then what went live."""
    now = graph.at
    many = Counter(unit.state for unit in graph.units)
    lead = graph.lead
    head = f"{graph.project} · {desk.clock(now)} · {len(graph.units)} open {'piece' if len(graph.units) == 1 else 'pieces'}: " + (", ".join(f"{many[state]} {state}" for state in STATES if many[state]) or "none")  # fmt: skip
    out = [head]
    if lead:
        out.append(f"Led by {desk.unit_of(lead.title) or lead.address[1][-8:]} on {lead.machine}, {lead.state}, last {since(now - lead.last)} ago")  # fmt: skip
    # Whatever there is too much of is counted, so that all of it stays one screen.
    asks, crowd, blind = (max(n, most - LINES) for n in (_ASKS, _GROUPS, _TROUBLE))
    out += [f"! {why}" for why in graph.trouble[:blind]]
    if len(graph.trouble) > blind:
        out.append(f"! and {len(graph.trouble) - blind} more that nobody can say right now")  # fmt: skip
    out.append(f"Waits for the person: {len(graph.waits) or 'nothing'}")
    out += [f"  ? {wait.asks}" + (f" (since {since(now - wait.since)})" if wait.since else "") for wait in graph.waits[:asks]]  # fmt: skip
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
            more[link.one].insert(
                0, f"after {names[link.other]}, which {_IS[states[link.other]]}"
            )
        elif link.kind == NEEDS:
            # `why` has it with the ticket already.
            continue
        else:
            more[link.one].append(f"part of {names[link.other]}")
    # One line for each lets a lead see all of them. Whatever room is left goes to the reasons of those that need somebody first.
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
    for key, its in sorted(groups.items(), key=lambda one: (not one[0], min(map(_rank, one[1])))):  # fmt: skip
        its.sort(key=_rank)
        title = f"{key} {tickets.get(key, '')}".rstrip() if key else "Without a ticket"
        if short and key and len(its) == 1:
            [row] = _row(its[0], more[its[0].id], now, True)
            body.append(row.strip() if row.strip().startswith(key) else f"{key} {row.strip()}")  # fmt: skip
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
        whose = (
            (desk.unit_of(lead.title) if lead else "") or by if by == "its lead" else by
        )
        rest.append(f"  {whose}: {len(its)} ({some}{', …' if len(its) > 6 else ''})")
    if len(ranked) > crowd:
        rest.append(f"  … and {sum(len(its) for _, its in ranked[crowd:])} with {len(ranked) - crowd} others")  # fmt: skip
    tail = [*rest, f"Live today: {len(graph.live) or 'nothing'}" + (": " + ", ".join(f"{name} {desk.clock(at)[:5]}" for name, at in graph.live[:8]) if graph.live else "") + (f" and {len(graph.live) - 8} more" if len(graph.live) > 8 else "")]  # fmt: skip
    if graph.silent:
        some = ", ".join(desk.unit_of(who.title) for who in graph.silent[:6])
        tail.append(f"Rest for half a day and more without a word: {len(graph.silent)} ({some}{', …' if len(graph.silent) > 6 else ''})")  # fmt: skip
    if graph.old:
        some = ", ".join(graph.old[:6])
        tail.append(f"Handed in long ago, not on the line, and nobody has said what became of it: {len(graph.old)} ({some}{', …' if len(graph.old) > 6 else ''})")  # fmt: skip
    room = most - len(out) - len(tail) - 1
    if len(body) > room:
        left = sum(" · next: " in row or "    next: " in row for row in body[room:])
        body = [*body[:room], f"… and {left} pieces more: `harness desk graph --all`"]
    return [*out, *body, *tail]


def _row(unit: Unit, more: Sequence[str], now: float, short: bool) -> list[str]:
    who = unit.who
    how = unit.state + (f", round {unit.round}" if unit.round else "")
    head = f"  {unit.name} · {how} for {since(now - unit.since)} · {who.machine}, {who.state}"  # fmt: skip
    then = f"next: {unit.next}" + (f" ({unit.by})" if unit.by != unit.name else "")
    if short:
        # What only repeats the state goes first.
        why = unit.why if unit.state in (WAITS, STUCK) and not unit.rests and unit.now else ""  # fmt: skip
        # Nobody may take a piece in without seeing that another one comes first.
        return [f"{head} · {then}" + (f" · {unit.needs}" if unit.needs else f" · {threads.one_line(why, 70)}" if why else "")]  # fmt: skip
    if unit.why:
        then += f" · because {unit.why}" if unit.state in (WAITS, STUCK) else f" · {unit.why}"  # fmt: skip
    if more:
        then += " · " + "; ".join(more[:3]) + (f"; {len(more) - 3} more links" if len(more) > 3 else "")  # fmt: skip
    return [f"{head}, {since(now - who.last)} ago", f"    {then}"]


# ---- As data ------------------------------------------------------------------------------------------------------------


def public(texts: Collection[str]) -> dict[str, str]:
    """These texts without the words that have a private name or a key in them. All in one look, however many they are, and a text that is
    still not fit to be seen after that isn't among them."""
    from harness_core import leak

    rules = leak.Ruleset.local(leak.Denylist.load_optional(paths.resolve().leak_denylist))  # fmt: skip

    def bad(its: Sequence[str]) -> set[str]:
        hits = leak.scan_text(rules, "\n".join(its)).hits
        # What is about the whole of it belongs to no line, and then nothing of it goes out.
        return {*its} if any(not 0 < hit.line <= len(its) for hit in hits) else {its[hit.line - 1] for hit in hits}  # fmt: skip

    its = {text: threads.one_line(text, 1000) for text in dict.fromkeys(texts) if text}
    if not (odd := bad([*its.values()])):
        return its
    words_ = bad(sorted({word for text in odd for word in text.split()}))
    less = {text: " ".join(word for word in text.split() if word not in words_) for text in odd}  # fmt: skip
    still = bad([text for text in less.values() if text]) if any(less.values()) else set[str]()  # fmt: skip
    clean = {text: less.get(said, said) for text, said in its.items()}
    return {text: said for text, said in clean.items() if said and said not in still}


def work(graph: Graph, *, inside: bool = False) -> Row:
    """The body `work` of the views of a project. No private name goes into it, unless it stays `inside`, with an agent here."""
    texts = ([text for unit in graph.units for text in (unit.name, unit.says, unit.next, unit.by, unit.why, unit.who.title)] + [link.why for link in graph.links] + [wait.asks for wait in graph.waits])  # fmt: skip
    fine = {text: text for text in texts if text} if inside else public(texts)

    def say(text: str, other: str = "") -> str:
        return fine.get(text, other)

    return {
        "format": FORMAT,
        "made": round(graph.at),
        "units": [
            {
                "id": unit.id,
                "name": say(unit.name, unit.ticket or f"piece {unit.id[:4]}"),
                "says": say(unit.says),
                "ticket": unit.ticket,
                "state": unit.state,
                "since": round(unit.since),
                "round": unit.round,
                "next": say(unit.next),
                "by": say(unit.by, "its lead"),
                "why": say(unit.why),
                "who": None if unit.closed else {
                    "title": say(unit.who.title, unit.ticket),
                    "link": unit.who.link,
                    "machine": unit.who.machine,
                    "state": unit.who.state,
                    "last": round(unit.who.last),
                },
                "parts": unit.parts,
            }
            for unit in graph.units
        ],
        "links": [{"from": link.one, "to": link.other, "kind": link.kind, "why": say(link.why)} for link in graph.links],
        "waits": [{"id": wait.id, "asks": say(wait.asks, "A question in a conversation"), "since": round(wait.since), "answers": [*wait.answers], "link": wait.link} for wait in graph.waits],
    }  # fmt: skip


def beside(body: Row, thread: Address, ticket: str = "", *, new: bool = False) -> list[str]:  # fmt: skip
    """What an agent has to know of the others when a piece begins, in four lines at most: who waits for it, what it waits for, who changes the
    same places, and who works on the same ticket. `body` is that of `work`. Of a `new` piece nobody knows yet which places it changes."""
    units: dict[str, Row] = {one["id"]: one for one in body.get("units", ())}
    mine = {id_ for id_, one in units.items() if one["who"] and one["who"]["link"] == _link(thread)}  # fmt: skip
    tickets = {ticket} if ticket else {units[id_]["ticket"] for id_ in mine} - {""}
    found: dict[str, tuple[int, str]] = {}

    def add(id_: str, rank: int, text: str) -> None:
        if id_ not in mine and id_ in units and (id_ not in found or found[id_][0] > rank):  # fmt: skip
            one = units[id_]
            how = one["who"]["state"] if one["who"] else "nobody is on it"
            found[id_] = rank, f"- {one['name']} ({one['state']}{f', {how}' if how != ALIVE else ''}) {text}"  # fmt: skip

    for link in body.get("links", ()):
        one, other, kind, why = link["from"], link["to"], link["kind"], link.get("why", "")  # fmt: skip
        if kind == NEEDS and units.get(other, {}).get("ticket") in tickets:
            add(one, 0, f"waits for this ticket: {why}")
        elif kind == NEEDS and units.get(one, {}).get("ticket") in tickets:
            add(other, 1, f"has to be done first: {why}")
        elif kind == AFTER and other in mine and not new:
            add(one, 0, "stands on your commits, so say there what you change in them")
        elif kind == AFTER and one in mine and not new:
            add(other, 1, "is what yours stands on")
        elif kind == SAME and {one, other} & mine and not new:
            add(other if one in mine else one, 2, f"changes the same places: {why}")
    for id_, one in units.items():
        # What is ready or only rests changes nothing any more that this piece could meet.
        if one["ticket"] in tickets and one["state"] in (BUILDING, REPAIR, READING):
            add(id_, 3, f"is on the same ticket, next: {one['next']}")
    return [threads.one_line(text, 260) for _, text in sorted(found.values())[:4]]


_BEFORE: Final = 40


def live(state: Path, graph: Graph) -> Row:
    """The body `live`: what runs, on how many places, what comes next, and what came before. Which version runs only stands there where this
    machine has seen it."""
    found: Row = {"format": FORMAT, "made": round(graph.at)}
    every = running.All(state)
    for repo in sorted(graph.repos):
        with suppress(HarnessError, OSError, ValueError):
            if not (runs := every.of(repo)) or not runs.tip:
                continue
            found |= {"version": runs.tip[:9], "commit": runs.tip}
            if not runs.sees:
                break
            last = next((one for one in reversed(live_runs.runs(paths.resolve(state_dir=str(state)), runs.repo)) if one.new == runs.tip and one.seen_at), None)  # fmt: skip
            if last:
                has, all_ = sum(at == runs.tip for at in last.places.values()), len(last.places) + len(last.away)  # fmt: skip
                found |= {"since": round(last.seen_at), "on": has, "of": all_}
                # Which places those are, and what a command said there, stays with us.
                away = {"still has the version before": len(last.places) - has, "can't be seen right now": len(last.away)}  # fmt: skip
                found["rest"] = ", ".join(f"{n} {what}" for what, n in away.items() if n)  # fmt: skip
            break
    ahead = [unit for state_ in (GOING, READY, READING, REPAIR) for unit in graph.units if unit.state == state_]  # fmt: skip
    fine = public([*(unit.name for unit in ahead), *(name for name, _ in (*graph.before, *graph.unseen, *graph.back))])  # fmt: skip
    found["next"] = [{"name": fine.get(unit.name, unit.ticket), "state": unit.state, "since": round(unit.since)} | ({"unsure": graph.unsure} if graph.unsure and unit.state == READY else {}) for unit in ahead]  # fmt: skip
    found |= {what: [{"name": fine[name], "at": round(at)} for name, at in its if name in fine] for what, its in (("unseen", graph.unseen), ("back", graph.back)) if its}  # fmt: skip
    found["before"] = [{"name": fine[name], "at": round(at)} for name, at in graph.before if name in fine][:_BEFORE]  # fmt: skip
    return found
