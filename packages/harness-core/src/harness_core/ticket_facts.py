"""What is known of the work on each ticket, out of what all machines have told: who works on it, what they have said and handed in,
what a reader found, and whether it is live.

What a machine forgets, because a thread is closed or an agent has said something else since, is remembered here. So a hand-in stays
known until it is live, whatever becomes of the one who wrote it."""

import re
from collections import Counter, defaultdict
from collections.abc import Collection, Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any, Final, NamedTuple

from harness_core import (
    board,
    desk,
    goes_on,
    neighbours,
    neighbours_list,
    readings,
    running,
    threads,
    ticket_of,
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
RUNS: Final = "\truns"
"""The same for what `running.asked` keeps of each hand-in. Without it Git compares all of them again after each start."""
KEPT_S: Final = 60 * 86_400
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
    """Which thread worked on which ticket, and since when. `of` is what was known, and it is brought up to date. Whoever helps
    or reads is no reason to say who builds it. One that is only called like a reader has handed in a commit, and no reader does
    that. `EXPECTED DATES (ABC-7, second part) · …` is EXPECTED DATES, and one that is only called like its ticket has no name
    of its own."""
    builds = {world.now(line.sender) for line in world.lines if line.tip}
    for machine, (shift, said) in world.tickets.items():
        for id_, one in said.get("threads", {}).items():
            title = world.titles.get((machine, id_), ("", 0))[0]
            if one["helps"] or (
                goes_on.reads(title) and world.now((machine, id_)) not in builds
            ):
                continue
            its: Row = of.setdefault(neighbours_list.join((machine, id_)), {"on": []})
            if not its["on"] or its["on"][-1][0] != one["ticket"]:
                its["on"].append([one["ticket"], one["since"] + shift])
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
    """Whoever leads a thread, now or when it was begun, and whoever leads those. With it what each has said on the desk."""

    def __init__(self, world: desk.World) -> None:
        self.world = world
        self.said: defaultdict[Address, list[desk.Line | desk.Ask]] = defaultdict(list)
        for one in (*world.lines, *(ask for ask in world.asks if ask.kind in desk.KINDS)):  # fmt: skip
            self.said[threads.follow(world.moves, one.sender)].append(one)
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


def gather(state: Path, world: desk.World, of: Row, kept: Row, now: float) -> dict[str, Facts]:  # fmt: skip
    """The facts of each ticket on which somebody works or has worked. What a hand-in said is noted in `kept`."""
    on: defaultdict[str, list[tuple[Address, float, float, Row]]] = defaultdict(list)
    for name, its in of.items():
        turns: list[tuple[str, float]] = [(key, float(at)) for key, at in its["on"] if ticket_of.KEY.fullmatch(key)]  # fmt: skip
        for (key, since), after in zip(turns, [*turns[1:], ("", 0.0)], strict=False):
            on[key].append((neighbours.address(name), since, after[1], its))
    lines: defaultdict[Address | str, list[desk.Line]] = defaultdict(list)
    asks: defaultdict[Address, list[desk.Ask]] = defaultdict(list)
    read: defaultdict[Address | str, list[readings.Reading]] = defaultdict(list)
    for line in world.lines:
        lines[line.ticket or threads.follow(world.moves, line.sender)].append(line)
    for ask in world.asks:
        if world.open(ask):
            sender = threads.follow(world.moves, ask.sender)
            asks[sender].append(ask._replace(sender=sender))
    with suppress(*readings.broken()):
        for one in sorted(readings.known(state, world, now).readings, key=lambda one: one.when):  # fmt: skip
            if one.state != readings.VOID:
                read[one.ticket or threads.follow(world.moves, one.writer)].append(one)  # fmt: skip
    there = {(key, threads.follow(world.moves, one[0])) for key, its in on.items() for one in its}  # fmt: skip
    hands = [(one.when, one.ticket, one.sender) for one in world.lines] + [(one.when, one.ticket, one.writer) for its in read.values() for one in its]  # fmt: skip
    for when, ticket, name in sorted(hands, reverse=True):
        writer = threads.follow(world.moves, name)
        if ticket and (ticket, writer) not in there:
            there.add((ticket, writer))
            on[ticket].append((writer, when, when, of.get(neighbours_list.join(writer)) or of.get(neighbours_list.join(name), {"name": ""})))  # fmt: skip
    machines = {name for name, _ in world.told.values()}
    units = {desk.unit_of(title) for title, _ in world.titles.values()} | {line.unit for line in world.lines}  # fmt: skip
    units = {name for name in units if name.isupper() and len(name) > 2}
    pauses = _pauses(world, machines | units, kept.get(PAUSES, {}))
    leads = _Leads(world)
    pages: defaultdict[str, dict[str, float]] = defaultdict(dict)
    declarations: defaultdict[str, set[tuple[str, str, float]]] = defaultdict(set)
    for shift, told in world.tickets.values():
        for key, some in told.get("pages", {}).items():
            pages[key] |= {link: at + shift for link, at in some}
        for key, versions in told.get("walks", {}).items():
            for version, page in versions.items():
                declarations[key].update((version, outcome, at) for outcome, (_, _, at) in page["shows"].items())  # fmt: skip
    from harness_core import change_follow

    changes = kept.get(change_follow.KEY, {})
    comparisons = change_follow.comparisons(state, world, changes)
    found: dict[str, Facts] = {}
    runs, asked = running.All(state), dict[str, Row]()
    for key, its in on.items():
        pause = pauses.get(key.rpartition("-")[0])
        who: list[Who] = []
        said, seen = [*lines[key]], [*read[key]]
        held: list[desk.Ask] = []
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
            if until != began:
                upto = until or world.at + _EARLY_S
                said += [line for line in lines[now_] if began - _EARLY_S <= line.when < upto]  # fmt: skip
                seen += [one for one in read[now_] if began - _EARLY_S <= one.when < upto]  # fmt: skip
            held += () if until else asks[now_]
            steps += () if until else [(text, done) for text, done in about["steps"]]
        who = [one for one in who if one.state != ELSEWHERE] or who[-1:]
        memory = kept.get(key, {})
        ready = max((line for line in said if line.ready), key=lambda line: line.when, default=None)  # fmt: skip
        before = _line(memory.get("handed"))
        handed = max(filter(None, (ready, before)), key=lambda line: line.when, default=None)  # fmt: skip
        other = max((line for line in said if not line.ready and not line.note), key=lambda line: line.when, default=None)  # fmt: skip
        if handed:
            pages[key] = {**dict.fromkeys(_LINK.findall(handed.seen), handed.when), **pages[key]}  # fmt: skip
        at, version = _live(runs, world, handed, memory, kept.get(RUNS, {}), asked) if handed else (0.0, "")  # fmt: skip
        hide = machines | units - {one.name for one in who}
        tip = handed.tip if handed and at else ""
        found[key] = Facts(
            key=key,
            who=who,
            said=other,
            handed=handed,
            asks=held,
            read=sorted(seen, key=lambda one: one.when),
            live=at,
            version=version,
            change=change_follow.link(changes, tip, key.rpartition("-")[0]),
            comparison=comparisons.get(tip[: board.SHORT], ""),
            steps=steps,
            pages=[*pages[key].items()],
            declarations=sorted(declarations[key]),
            hide=hide,
            lead=_word(world, leads, key, who, hide),
            pause=pause and pause.said,
            unseen=any(not one.state and one.address[0] in world.unseen for one in who),
        )
    kept[RUNS] = asked
    return found


def _word(world: desk.World, leads: _Leads, key: str, who: Sequence[Who], hide: Collection[str]) -> Said | None:  # fmt: skip
    """What whoever leads this work has said last about it on the desk, to its agent or about its unit, or as an answer. It counts until
    something is done here again. A last turn right after it only tidies up."""
    its = {one.address for one in who}
    names = {name + end for name in {key, *(one.name for one in who)} - {""} for end in ("", desk.NOTE)}  # fmt: skip
    above = {lead for one in its for lead in leads.of(one)} - its
    after = max(one.last for one in who) - QUIET_S
    said: list[Said] = []
    for one in (one for sender in its for one in leads.said[sender] if isinstance(one, desk.Ask)):  # fmt: skip
        mark = world.mark(one.id)
        if mark.over >= one.at and mark.said:
            said.append(Said(mark.first, mark.said))
    for one in (one for sender in above for one in leads.said[sender]):
        if isinstance(one, desk.Line) or world.open(one):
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


def _live(runs: running.All, world: desk.World, handed: desk.Line, memory: Row, known: Row, asked: Row) -> tuple[float, str]:  # fmt: skip
    """Since when a hand-in runs and as which version. `running` says so wherever that can be seen here. Where it can't, or was seen later
    elsewhere, whoever has seen it has said it on the desk. What was known last only counts if nobody has said anything. Until
    27 December 2026 a mark had the time of the hand-in, whoever had seen it. The commit can stand in a second repository as
    well, and run there. What is worth keeping of the answers goes from `known` to `asked`."""
    last: Row = memory.get("handed") or {}
    before: tuple[float, str] = (*memory["live"],) if memory.get("live") and last.get("tip") == handed.tip else (0.0, "")  # fmt: skip
    mark = world.mark(handed.key)
    said = mark.said if mark.over >= handed.at else ""
    if said == desk.LIVE and not before[0]:
        before = mark.first, ""
    repos = world.repos.get(threads.follow(world.moves, handed.sender), ()) or memory.get("repos", ())  # fmt: skip
    no = said in (desk.LANDED, desk.BACK)
    for repo in repos if handed.tip else ():
        with suppress(HarnessError, OSError, ValueError):
            if not (one := runs.of(repo)) or (said and mark.seen != mark.over and mark.seen > running.looked(one)):  # fmt: skip
                continue
            place = f"{repo} {handed.tip}"
            seen, asked[place] = running.asked(one, handed.tip, before, known.get(place, {}))  # fmt: skip
            if seen and seen[0]:
                return seen[0], seen[1][:9]
            no = no or bool(seen)
    return (0.0, "") if no else before


def places(world: desk.World, facts: Facts) -> Collection[str]:
    """The repositories in which somebody works on this ticket."""
    return sorted({repo for one in facts.who for repo in world.repos.get(one.address, ())})  # fmt: skip
