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
RUNS: Final = "\truns"
KEPT_S: Final = 60 * 86_400
_EARLY_S: Final = 120
MANY: Final = 5
TOGETHER_S: Final = 900
NEAR_S: Final = 3 * 3600
_LINE: Final = ("sender", "unit", "lead", "ready", "text", "unchecked", "branch", "tip", "file", "at", "when", "asked", "seen", "different")


def remembers(world: desk.World, of: Row) -> Row:
    builds = {world.now(line.sender) for line in world.lines if line.tip}
    for machine, (shift, said) in world.tickets.items():
        for id_, one in said.get("threads", {}).items():
            title = world.titles.get((machine, id_), ("", 0))[0]
            if one["helps"] or (goes_on.reads(title) and world.now((machine, id_)) not in builds):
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
    shift, said = world.tickets.get(who[0], (0.0, {}))
    if not (its := said.get("rests", {}).get(who[1])):
        return threads.Rest(0, "", "", 0)
    at, until = its["at"], its["until"]
    return threads.Rest(at and at + shift, its["by"], its["why"], until and until + shift)


class _Pause(NamedTuple):
    said: Said
    times: list[float]
    who: set[Address]


def _pauses(world: desk.World, hide: Collection[str], before: Mapping[str, tuple[float, str]]) -> dict[str, _Pause]:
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
        times = [one[0] for one, last in zip(its, its[MANY - 1 :], strict=False) if last[0] - one[0] <= TOGETHER_S]
        along = [one for one in its if any(0 <= one[0] - at <= TOGETHER_S for at in times)]
        if not times or sum(at > times[-1] + TOGETHER_S for at in ends[project]) >= len(along):
            continue
        why = Counter(why for at, why, _ in along if at <= times[0] + TOGETHER_S).most_common(1)[0][0]
        said = min(Said(times[0], plain(why, hide)), Said(*before.get(project, (world.at, ""))))
        found[project] = _Pause(said, [said.when, *times], {who for _, _, who in along})
    return found


class _Leads:
    def __init__(self, world: desk.World) -> None:
        self.world = world
        self.said: defaultdict[Address, list[desk.Line | desk.Ask]] = defaultdict(list)
        for one in (*world.lines, *(ask for ask in world.asks if ask.kind in desk.KINDS)):
            self.said[threads.follow(world.moves, one.sender)].append(one)
        self.gave = {threads.follow(world.moves, old): lead for old, lead in world.led.items() if lead != desk.NOBODY}

    def of(self, who: Address) -> set[Address]:
        found, todo = set[Address](), [who]
        while todo:
            one = todo.pop()
            for lead in (who_hears.leads(self.world, one), self.gave.get(one)):
                if lead and (now := threads.follow(self.world.moves, lead)) not in found | {who}:
                    found.add(now)
                    todo.append(now)
        return found


def gather(state: Path, world: desk.World, of: Row, kept: Row, now: float) -> dict[str, Facts]:
    on: defaultdict[str, list[tuple[Address, float, float, Row]]] = defaultdict(list)
    for name, its in of.items():
        turns: list[tuple[str, float]] = [(key, float(at)) for key, at in its["on"] if ticket_of.KEY.fullmatch(key)]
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
        for one in sorted(readings.known(state, world, now).readings, key=lambda one: one.when):
            if one.state != readings.VOID:
                read[one.ticket or threads.follow(world.moves, one.writer)].append(one)
    there = {(key, threads.follow(world.moves, one[0])) for key, its in on.items() for one in its}
    hands = [(one.when, one.ticket, one.sender) for one in world.lines] + [(one.when, one.ticket, one.writer) for its in read.values() for one in its]
    for when, ticket, name in sorted(hands, reverse=True):
        writer = threads.follow(world.moves, name)
        if ticket and (ticket, writer) not in there:
            there.add((ticket, writer))
            on[ticket].append((writer, when, when, of.get(neighbours_list.join(writer)) or of.get(neighbours_list.join(name), {"name": ""})))
    machines = {name for name, _ in world.told.values()}
    units = {desk.unit_of(title) for title, _ in world.titles.values()} | {line.unit for line in world.lines}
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
                declarations[key].update((version, outcome, at) for outcome, (_, _, at) in page["shows"].items())
    from harness_core import change_follow

    changes = kept.get(change_follow.KEY, {})
    comparisons = change_follow.comparisons(state, world, changes)
    found: dict[str, Facts] = {}
    runs, asked = running.All(state, kept.get(RUNS)), dict[str, Row]()
    for key, its in on.items():
        pause = pauses.get(key.rpartition("-")[0])
        who: list[Who] = []
        said, seen = [*lines[key]], [*read[key]]
        held: list[desk.Ask] = []
        steps: list[tuple[str, bool]] = []
        for address_, began, until, about in sorted(its, key=lambda one: one[1]):
            now_ = threads.follow(world.moves, address_)
            state_ = ELSEWHERE if until else world.states.get(now_, "")
            last = until or world.last.get(now_) or world.titles.get(now_, ("", 0))[1] or about["at"]
            one = Who(now_, about["name"], began, state_, last)
            if not until and state_:
                rest = _rest(world, now_)
                by = (
                    ""
                    if not rest.by
                    else "A person"
                    if rest.by == threads.PERSON
                    else "Its lead"
                    if threads.follow(world.moves, neighbours.address(rest.by)) in leads.of(now_)
                    else "Another agent"
                )
                one = one._replace(stopped=rest.at, by=by, why=rest.why, until=rest.until)
                if pause:
                    near = not rest.at and any(abs(last - at) < NEAR_S for at in pause.times)
                    one = one._replace(along=near or now_ in pause.who)
            who.append(one)
            if until != began:
                upto = until or world.at + _EARLY_S
                said += [line for line in lines[now_] if began - _EARLY_S <= line.when < upto]
                seen += [one for one in read[now_] if began - _EARLY_S <= one.when < upto]
            held += () if until else asks[now_]
            steps += () if until else [(text, done) for text, done in about["steps"]]
        who = [one for one in who if one.state != ELSEWHERE] or who[-1:]
        memory = kept.get(key, {})
        ready = max((line for line in said if line.ready), key=lambda line: line.when, default=None)
        before = _line(memory.get("handed"))
        handed = max(filter(None, (ready, before)), key=lambda line: line.when, default=None)
        other = max((line for line in said if not line.ready and not line.note), key=lambda line: line.when, default=None)
        if handed:
            pages[key] = {**dict.fromkeys(_LINK.findall(handed.seen), handed.when), **pages[key]}
        at, version = _live(runs, world, handed, memory, kept.get(RUNS, {}), asked) if handed else (0.0, "")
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


def _word(world: desk.World, leads: _Leads, key: str, who: Sequence[Who], hide: Collection[str]) -> Said | None:
    its = {one.address for one in who}
    names = {name + end for name in {key, *(one.name for one in who)} - {""} for end in ("", desk.NOTE)}
    above = {lead for one in its for lead in leads.of(one)} - its
    after = max(one.last for one in who) - QUIET_S
    said: list[Said] = []
    for one in (one for sender in its for one in leads.said[sender] if isinstance(one, desk.Ask)):
        mark = world.mark(one.id)
        if mark.over >= one.at and mark.said:
            said.append(Said(mark.first, mark.said))
    for one in (one for sender in above for one in leads.said[sender]):
        if isinstance(one, desk.Line) or world.open(one):
            to, about = threads.follow(world.moves, one.lead), threads.TICKET.findall(one.unit)
            if one.unit in names or key in about or to in its and not about:
                said.append(Said(one.when, one.text))
    last = max(said, default=None)
    if not last or last.when < after or not (text := plain(last.text, hide, names)):
        return None
    return Said(last.when, text)


def noted(line: desk.Line | None) -> Row | None:
    return {name: getattr(line, name) for name in _LINE} if line else None


def _line(said: Row | None) -> desk.Line | None:
    if not said:
        return None
    with suppress(TypeError, KeyError):
        both: Any = {name: tuple(said[name]) for name in ("sender", "lead")}
        return desk.Line(**{**said, **both})
    return None


def _live(runs: running.All, world: desk.World, handed: desk.Line, memory: Row, known: Row, asked: Row) -> tuple[float, str]:
    last: Row = memory.get("handed") or {}
    before: tuple[float, str] = (*memory["live"],) if memory.get("live") and last.get("tip") == handed.tip else (0.0, "")
    mark = world.mark(handed.key)
    said = mark.said if mark.over >= handed.at else ""
    if said == desk.LIVE and not before[0]:
        before = mark.first, ""
    repos = world.repos.get(threads.follow(world.moves, handed.sender), ()) or memory.get("repos", ())
    no = said in (desk.LANDED, desk.BACK)
    for repo in repos if handed.tip else ():
        with suppress(HarnessError, OSError, ValueError):
            if not (one := runs.of(repo)):
                continue
            place = f"{repo} {handed.tip}"
            history = one.history_only or known.get(place, {}).get("history_only", False)
            no = no or history
            if said and not (history and said == desk.LIVE) and mark.seen != mark.over and mark.seen > running.looked(one):
                continue
            seen, asked[place] = running.asked(one, handed.tip, before, known.get(place, {}))
            if seen and seen[0]:
                return seen[0], seen[1][:9]
            no = no or bool(seen)
    return (0.0, "") if no else before


def places(world: desk.World, facts: Facts) -> Collection[str]:
    return sorted({repo for one in facts.who for repo in world.repos.get(one.address, ())})
