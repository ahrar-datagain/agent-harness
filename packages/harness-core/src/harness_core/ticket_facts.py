"""What is known of the work on each ticket, out of what all machines have told: who works on it, what they have said and handed in,
what a reader found, and whether it is live.

What a machine forgets, because a thread is closed or an agent has said something else since, is remembered here. So a hand-in stays
known until it is live, whatever becomes of the one who wrote it."""

import re
import time
from bisect import bisect_left
from collections import Counter, defaultdict
from collections.abc import Collection, Mapping, Sequence
from contextlib import suppress
from functools import lru_cache
from pathlib import Path
from typing import Any, Final, NamedTuple

from harness_core import (
    desk,
    goes_on,
    live,
    migration_map,
    neighbours,
    neighbours_list,
    older,
    older_git,
    parity,
    readings,
    threads,
    ticket_of,
    who_has,
    who_hears,
)
from harness_core.errors import HarnessError
from harness_core.neighbours import Row
from harness_core.threads import Address
from harness_core.ticket_shows import ELSEWHERE, QUIET_S, Facts, Said, Who, plain

_BRACKET: Final = re.compile(rf"\s*\((?:[^)]*|[^)]*{threads.TICKET.pattern}[^)]*\))$")
_LINK: Final = re.compile(r"https?://[^\s<>()\"'`]+[^\s<>()\"'`.,;:!?]")
PAUSES: Final = "\tpauses"
"""The name under which the writer keeps what the tickets say of a pause of all agents."""
KEPT_S: Final = 60 * 86_400
_MOST: Final = 0.9
"""Of the lines that a piece has added so many have to stand in a version that has taken it in. Counted on 41 pieces: right after it came
it was 95 % and more, days later 66 % at the least, and 26 % at the most of those that never came."""
_ENOUGH, _SHORT, _FILES = 10, 11, 150
_EARLY_S: Final = 120
"""Clocks differ, and an order arrives some seconds before anybody can note it."""
MANY: Final = 5
TOGETHER_S: Final = 900
"""If so many threads of one project are stopped within so long, somebody has stopped all of them, and not each for a reason of its
own. On 26 December 2026 the three times that it happened were 15 threads in 2 minutes, 11 in 1 and 16 in 1."""
NEAR_S: Final = 3 * 3600
"""Whoever ended a turn by itself so shortly before that, or after it, rests because of it as well. Of 14,136 rests between two turns
99 of 100 were shorter. Who had stood still for longer had been forgotten before."""
_LINE: Final = ("sender", "unit", "lead", "ready", "text", "unchecked", "branch", "tip", "file", "at", "when", "asked", "seen", "different")  # fmt: skip


def remembers(world: desk.World, of: Row) -> Row:
    """Which thread worked on which ticket, and since when. `of` is what was known, and it is brought up to date."""
    for machine, (shift, said) in world.tickets.items():
        for id_, one in said.get("threads", {}).items():
            title = world.titles.get((machine, id_), ("", 0))[0]
            if one["helps"] or goes_on.reads(title):
                # Whoever helps or reads is no reason to say who builds it.
                continue
            its: Row = of.setdefault(neighbours_list.join((machine, id_)), {"on": []})
            if not its["on"] or its["on"][-1][0] != one["ticket"]:
                its["on"].append([one["ticket"], one["since"] + shift])
            # `EXPECTED DATES (ABC-7, second part) · …` is EXPECTED DATES, and so is `EXPECTED DATES (ABC-7) · …`. One that is only called like
            # its ticket has no name of its own.
            name = _BRACKET.sub("", desk.unit_of(title))
            its |= {
                "name": "" if ticket_of.KEY.fullmatch(name) else name,
                "steps": one["steps"],
                "at": world.at,
            }
    for name in list(of):
        if world.at - of[name].get("at", world.at) > KEPT_S:
            del of[name]
    return of


def _rest(world: desk.World, who: Address) -> threads.Rest:
    """Why a thread rests, as its own machine says it, by the clock here."""
    shift, said = world.tickets.get(who[0], (0.0, {}))
    if not (its := said.get("rests", {}).get(who[1])):
        return threads.Rest(0, "", "", 0)
    at, until = its["at"], its["until"]
    return threads.Rest(at and at + shift, its["by"], its["why"], until and until + shift)  # fmt: skip


class _Pause(NamedTuple):
    """All agents of a project were stopped: since when, and why, when they were stopped again after some had gone on, and which ones."""

    said: Said
    times: list[float]
    who: set[Address]


def _pauses(world: desk.World, hide: Collection[str], before: Mapping[str, tuple[float, str]]) -> dict[str, _Pause]:  # fmt: skip
    """The projects whose agents are all stopped. It is over once as many have worked again as still stand. `before` is what the tickets
    say of it already. That stays while it lasts: who goes on first takes the first Stop along, and it would begin later each time."""
    stops: defaultdict[str, list[tuple[float, str, Address]]] = defaultdict(list)
    ends: defaultdict[str, list[float]] = defaultdict(list)
    for machine, (_, said) in world.tickets.items():
        for id_, one in said.get("threads", {}).items():
            who, project = (machine, id_), one["ticket"].rpartition("-")[0]
            rest, works = _rest(world, who), world.states.get(who) in desk.WORKS
            if rest.at and not works:
                stops[project].append((rest.at, rest.why, who))
            else:
                ends[project].append(world.at if works else world.last.get(who, 0))
    found: dict[str, _Pause] = {}
    for project, its in stops.items():
        its.sort()
        times = [one[0] for one, last in zip(its, its[MANY - 1 :], strict=False) if last[0] - one[0] <= TOGETHER_S]  # fmt: skip
        along = [one for one in its if any(0 <= one[0] - at <= TOGETHER_S for at in times)]  # fmt: skip
        if not times or sum(at > times[-1] + TOGETHER_S for at in ends[project]) >= len(along):  # fmt: skip
            continue
        why = Counter(why for at, why, _ in along if at <= times[0] + TOGETHER_S).most_common(1)[0][0]  # fmt: skip
        said = min(Said(times[0], plain(why, hide)), Said(*before.get(project, (world.at, ""))))  # fmt: skip
        found[project] = _Pause(said, [said.when, *times], {who for _, _, who in along})
    return found


class _Leads:
    """Whoever leads a thread, now or when it was begun, and whoever leads those."""

    def __init__(self, world: desk.World) -> None:
        self.world = world
        self.gave = {threads.follow(world.moves, old): lead for old, lead in world.led.items() if lead != desk.NOBODY}  # fmt: skip

    def of(self, who: Address) -> set[Address]:
        found, todo = set[Address](), [who]
        while todo:
            one = todo.pop()
            for lead in (who_hears.leads(self.world, one), self.gave.get(one)):
                if lead and (now := threads.follow(self.world.moves, lead)) not in found | {who}:  # fmt: skip
                    found.add(now)
                    todo.append(now)
        return found


def gather(state: Path, world: desk.World, of: Row, kept: Mapping[str, Row], now: float) -> dict[str, Facts]:  # fmt: skip
    """The facts of each ticket on which somebody works or has worked. What a hand-in said is noted in `kept`."""
    on: defaultdict[str, list[tuple[Address, float, float, Row]]] = defaultdict(list)
    for name, its in of.items():
        turns: list[tuple[str, float]] = [(key, float(at)) for key, at in its["on"]]
        for (key, since), after in zip(turns, [*turns[1:], ("", 0.0)], strict=True):
            on[key].append((neighbours.address(name), since, after[1], its))
    lines: defaultdict[Address, list[desk.Line]] = defaultdict(list)
    asks: defaultdict[Address, list[desk.Ask]] = defaultdict(list)
    read: defaultdict[Address, list[readings.Reading]] = defaultdict(list)
    for line in world.lines:
        lines[threads.follow(world.moves, line.sender)].append(line)
    for ask in world.asks:
        if world.open(ask):
            sender = threads.follow(world.moves, ask.sender)
            asks[sender].append(ask._replace(sender=sender))
    with suppress(*readings.broken()):
        for one in sorted(readings.known(state, world, now).readings, key=lambda one: one.when):  # fmt: skip
            if one.state != readings.VOID:
                read[threads.follow(world.moves, one.writer)].append(one)
    machines = {name for name, _ in world.told.values()}
    units = {desk.unit_of(title) for title, _ in world.titles.values()} | {line.unit for line in world.lines}  # fmt: skip
    # A name in capitals is one of ours. A word with which a sentence begins is not.
    units = {name for name in units if name.isupper() and len(name) > 2}
    pauses = _pauses(world, machines | units, kept.get(PAUSES, {}))
    leads = _Leads(world)
    pages: defaultdict[str, dict[str, float]] = defaultdict(dict)
    for shift, told in world.tickets.values():
        for key, some in told.get("pages", {}).items():
            pages[key] |= {link: at + shift for link, at in some}
    found: dict[str, Facts] = {}
    versions = _Lines(state)
    for key, its in on.items():
        pause = pauses.get(key.rpartition("-")[0])
        who: list[Who] = []
        said: list[desk.Line] = []
        held: list[desk.Ask] = []
        seen: list[readings.Reading] = []
        steps: list[tuple[str, bool]] = []
        for address_, began, until, about in sorted(its, key=lambda one: one[1]):
            now_ = threads.follow(world.moves, address_)
            state_ = ELSEWHERE if until else world.states.get(now_, "")
            last = until or world.last.get(now_) or world.titles.get(now_, ("", 0))[1] or about["at"]  # fmt: skip
            one = Who(now_, about["name"], began, state_, last)
            if not until and state_:
                rest = _rest(world, now_)
                by = "" if not rest.by else "A person" if rest.by == threads.PERSON else "Its lead" if threads.follow(world.moves, neighbours.address(rest.by)) in leads.of(now_) else "Another agent"  # fmt: skip
                one = one._replace(stopped=rest.at, by=by, why=rest.why, until=rest.until)  # fmt: skip
                if pause:
                    near = not rest.at and any(abs(last - at) < NEAR_S for at in pause.times)  # fmt: skip
                    one = one._replace(along=near or now_ in pause.who)
            who.append(one)
            upto = until or world.at + _EARLY_S
            said += [line for line in lines[now_] if began - _EARLY_S <= line.when < upto]  # fmt: skip
            seen += [one for one in read[now_] if began - _EARLY_S <= one.when < upto]
            held += () if until else asks[now_]
            steps += () if until else [(text, done) for text, done in about["steps"]]
        # Somebody who went on to another ticket has left this one to whoever is still there.
        who = [one for one in who if one.state != ELSEWHERE] or who[-1:]
        memory = kept.get(key, {})
        ready = max((line for line in said if line.ready), key=lambda line: line.when, default=None)  # fmt: skip
        before = _line(memory.get("handed"))
        handed = max(filter(None, (ready, before)), key=lambda line: line.when, default=None)  # fmt: skip
        other = max((line for line in said if not line.ready), key=lambda line: line.when, default=None)  # fmt: skip
        if handed:
            # What somebody shows to say how it was tried has come out of this work as well.
            pages[key] = {**dict.fromkeys(_LINK.findall(handed.seen), handed.when), **pages[key]}  # fmt: skip
        at, version = versions.of(world, handed, memory) if handed else (0.0, "")
        hide = machines | units - {one.name for one in who}
        found[key] = Facts(
            key=key,
            who=who,
            said=other,
            handed=handed,
            asks=held,
            read=seen,
            live=at,
            version=version,
            steps=steps,
            pages=[*pages[key].items()],
            hide=hide,
            lead=_word(world, leads, key, who, hide),
            pause=pause and pause.said,
            unseen=any(not one.state and one.address[0] in world.unseen for one in who),
        )
    return found


def _word(world: desk.World, leads: _Leads, key: str, who: Sequence[Who], hide: Collection[str]) -> Said | None:  # fmt: skip
    """What whoever leads this work has said last about it on the desk, to its agent or about its unit, or as an answer. It counts until
    something is done here again. A last turn right after it only tidies up."""
    its = {one.address for one in who}
    names = {key, *(one.name for one in who)} - {""}
    above = {lead for one in its for lead in leads.of(one)} - its
    after = max(one.last for one in who) - QUIET_S
    said: list[Said] = []
    for one in (*world.lines, *(ask for ask in world.asks if ask.kind in desk.KINDS)):
        if isinstance(one, desk.Ask) and threads.follow(world.moves, one.sender) in its:
            mark = world.mark(one.id)
            if mark.over >= one.at and mark.said:
                said.append(Said(mark.first, mark.said))
        elif threads.follow(world.moves, one.sender) in above and (isinstance(one, desk.Line) or world.open(one)):  # fmt: skip
            to, about = threads.follow(world.moves, one.lead), threads.TICKET.findall(one.unit)  # fmt: skip
            if one.unit in names or key in about or to in its and not about:
                said.append(Said(one.when, one.text))
    last = max(said, default=None)
    if not last or last.when < after or not (text := plain(last.text, hide, names)):
        return None
    return Said(last.when, text)


def noted(line: desk.Line | None) -> Row | None:
    """A hand-in in the form in which it is kept."""
    return {name: getattr(line, name) for name in _LINE} if line else None


def _line(said: Row | None) -> desk.Line | None:
    if not said:
        return None
    with suppress(TypeError, KeyError):
        both: Any = {name: tuple(said[name]) for name in ("sender", "lead")}
        return desk.Line(**{**said, **both})
    return None


class _Lines:
    """The live line of each repository that is here, asked once for all tickets."""

    def __init__(self, state: Path) -> None:
        self.state = state
        self.tips: dict[str, tuple[Path, str]] = {}
        self.places: dict[str, Path] | None = None

    def tip(self, repo: str) -> tuple[Path, str] | None:
        if self.places is None:
            self.places = older.repositories(self.state)
        if repo not in self.tips and repo in self.places:
            self.tips[repo] = self.places[repo], older_git.version(self.places[repo]).tip  # fmt: skip
        return self.tips.get(repo)

    def of(self, world: desk.World, handed: desk.Line, memory: Row) -> tuple[float, str]:  # fmt: skip
        """Since when a hand-in is live and as which version. This is the one place that says so for a ticket. Where a project says
        how to see what runs, only a version that was seen counts. Elsewhere it is live as soon as it stands on the live line."""
        if memory.get("live") and memory.get("handed", {}).get("tip") == handed.tip:
            return memory["live"][0], memory["live"][1]
        mark = world.mark(handed.key)
        if mark.said == desk.LIVE and mark.over >= handed.at:
            return mark.over, ""
        if not handed.tip:
            return 0.0, ""
        repos: Sequence[str] = [*world.repos.get(threads.follow(world.moves, handed.sender), ())]  # fmt: skip
        repos = repos or memory.get("repos", ())
        # harness: allow-loop-io the one or two repositories in which its agent works
        for repo in repos:
            with suppress(HarnessError, OSError, ValueError):
                if (there := self.tip(repo)) and there[1]:
                    seen = live.seen_running(self.state, there[0])
                    # What was there before the first version that was seen has only the line to say so.
                    at, version = _seen(there[0], seen, handed.tip) or _since(*there, handed.tip)  # fmt: skip
                    if at:
                        return at, version[:9]
        return 0.0, ""


@lru_cache(maxsize=1024)
def _seen(repo: Path, versions: Sequence[tuple[str, float]], tip: str) -> tuple[float, str] | None:  # fmt: skip
    """The first version seen running that has this work. None if nobody has seen any, or if it was live before the first."""
    if not versions:
        return None
    [full] = who_has.commits_of(repo, [tip])
    if not full or not _in(repo, full, versions[-1][0]):
        return 0.0, ""
    first = bisect_left(versions, True, key=lambda one: _in(repo, full, one[0]))
    return (versions[first][1], versions[first][0]) if first else None


@lru_cache(maxsize=1024)
def _since(repo: Path, live: str, tip: str) -> tuple[float, str]:
    """When this work came onto the live line and with which version, by the log that Git keeps of it here. 0 if it isn't on it."""
    [full] = who_has.commits_of(repo, [tip])
    if not full or not _in(repo, full, live):
        return 0.0, ""
    line_ = migration_map.settings_of(repo).get("live") or "origin/main"
    log = parity.read(repo, "log", "-g", "-n", "60", "--date=unix", "--format=%H%x00%gd", f"{parity.REMOTE}{line_}", "--")  # fmt: skip
    rows = [line.split("\0") for line in log.decode().splitlines() if "\0" in line]
    there = [(oid, float(when.rpartition("@{")[2].rstrip("}"))) for oid, when in rows]
    # The newest stands first. What once came onto the line stays there, so the first with it is found in six questions.
    first = bisect_left(there, True, key=lambda one: not _in(repo, full, one[0]))
    return (there[first - 1][1], there[first - 1][0]) if first else (time.time(), live)


def _in(repo: Path, tip: str, line: str) -> bool:
    """Whether work is in a version: as the same commit, or, if a lead has put it together anew, with nearly all the lines it has added."""
    if not parity.outside(repo, {tip}, [line]):
        return True
    base = parity.read(repo, "merge-base", line, tip, missing=True).decode().strip()
    if not base:
        return False
    changed = parity.read(repo, "diff", "--name-only", "--no-renames", "-z", base, tip)
    names = [name for name in changed.split(b"\0") if name]
    if len(names) > _FILES:
        return False
    there = parity.read(repo, "cat-file", "--batch", data=b"".join(line.encode() + b":" + name + b"\n" for name in names if b"\n" not in name))  # fmt: skip
    # Which file a line stands in now says nothing: a part can have been moved while it was put together.
    now = {one.strip() for one in there.splitlines()}
    diff = parity.read(repo, "diff", "-U0", "--no-renames", "--no-ext-diff", "--no-color", base, tip)  # fmt: skip
    added = [one[1:].strip() for one in diff.splitlines() if one[:1] == b"+" and one[:4] != b"+++ "]  # fmt: skip
    # A short line stands everywhere, and a few are no proof.
    added = [one for one in added if len(one) > _SHORT]
    return len(added) >= _ENOUGH and sum(one in now for one in added) >= _MOST * len(added)  # fmt: skip


def places(world: desk.World, facts: Facts) -> Collection[str]:
    """The repositories in which somebody works on this ticket."""
    return sorted({repo for one in facts.who for repo in world.repos.get(one.address, ())})  # fmt: skip
