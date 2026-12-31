import math
import re
from bisect import bisect_right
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
_LINE: Final = ("sender", "unit", "lead", "ready", "text", "unchecked", "branch", "tip", "file", "at", "when", "asked", "seen", "different", "ticket")


def _keep_turns(its: Row, provisional: set[float]) -> None:
    on = its["on"]
    its["observed"] = [its["seen"], len(on), its.get("direct")]
    cuts = [at for key, at in on if not key and at in provisional]
    if cuts:
        its["partial"] = cuts[-1]
        its["provisional"] = cuts
    else:
        its.pop("partial", None)
        its.pop("provisional", None)


def _prior_turns(its: Row) -> None:
    on = its["on"]
    before = its.get("seen")
    saved = its.get("provisional", ())
    observed, count, direct = its.get("observed", (None, len(on), None))
    changed = observed != before or direct != its.get("direct") or its.get("partial") != (saved[-1] if saved else None)
    if not before or (not changed and count == len(on)):
        return
    provisional: set[float] = set()
    if last := its.get("partial"):
        blanks = Counter(at for key, at in on if not key)
        if direct != its.get("direct") or (changed and "direct" in its and (not on or not on[-1][0])):
            saved = ()
        provisional.update(at for at in (*saved, last) if blanks[at] == 1)
    if changed:
        count = next((i for i, (key, at) in enumerate(on) if i and (at <= on[i - 1][1] or (key and at > before))), len(on))
    if count < len(on):
        prefix = {at: key for key, at in on[:count]}
        if not count or on[count - 1][0]:
            cut = math.nextafter(before, math.inf)
            prefix[cut] = ""
            if on[count][0] or on[count][1] > before:
                provisional.add(cut)
        for key, at in on[count:]:
            if not key:
                prefix[at] = ""
                provisional.discard(at)
        its["on"] = [[key, at] for at, key in sorted(prefix.items())]
    _keep_turns(its, provisional)


def _merge_turns(its: Row, proof: Row, one: Row, before: float, provisional: set[float]) -> None:
    offset = its["shift"]
    turns = [(key, at + offset) for key, at in proof["on"]]
    start = turns[0][1]
    older = {at: key for key, at in its["on"] if at < start or not key and at not in provisional}
    provisional.intersection_update(older)
    if before and before < start and older and (latest := max(older)) <= before and older[latest]:
        cut = math.nextafter(before, math.inf)
        if cut < start:
            older[cut] = ""
            provisional.add(cut)
    if proof.get("partial") and turns[-1][1] not in older:
        provisional.add(turns[-1][1])
    for key, at in turns:
        older.setdefault(at, key)
    its["direct"] = proof["direct"] and proof["direct"] + offset
    latest = max(older)
    if one and its["direct"] > latest and not older[latest]:
        older[its["direct"]] = one["ticket"]
    its["on"] = [[key, at] for at, key in sorted(older.items())]


def remembers(world: desk.World, of: Row) -> Row:
    for its in of.values():
        _prior_turns(its)
    builds = {world.now(line.sender) for line in world.lines if line.tip}
    for machine, (shift, said) in world.tickets.items():
        if said.get("unavailable"):
            continue
        current: Row = said.get("threads", {})
        history: Row = said.get("history", {})
        for id_ in current.keys() | history.keys():
            one: Row = current.get(id_, {})
            who = machine, id_
            title = world.titles.get(who, ("", 0))[0]
            if one.get("helps") or (goes_on.reads(title) and world.now(who) not in builds):
                continue
            seen = world.listed.get(machine, world.at) - shift
            if id_ in history:
                proof = history[id_]
                if not proof or proof["on"][-1][0] != one.get("ticket", ""):
                    continue
            its: Row = of.setdefault(neighbours_list.join(who), {"on": []})
            offset = its.setdefault("shift", shift)
            before = its.get("seen", its.get("at", 0))
            if seen + offset < before:
                continue
            provisional = set(its.get("provisional", ()))
            if id_ in history:
                _merge_turns(its, history[id_], one, before, provisional)
            else:
                on = its["on"]
                key, since = one["ticket"], one["since"]
                if not since:
                    if on and on[-1][0]:
                        on.append(["", math.nextafter(before, math.inf) if before else 0])
                elif not key:
                    at = since + offset
                    provisional.discard(at)
                    i = bisect_right(on, at, key=lambda turn: turn[1])
                    if i and on[i - 1][1] == at:
                        on[i - 1] = ["", at]
                    else:
                        on.insert(i, ["", at])
                elif not on:
                    on.append([key, since + offset])
                elif key != on[-1][0] and since + offset > on[-1][1]:
                    if on[-1][0] and before and (cut := math.nextafter(before, math.inf)) < since + offset:
                        provisional.add(cut)
                        on.append(["", cut])
                    on.append([key, since + offset])
            turns = its["on"]
            expired = sum(at < world.at - KEPT_S for _, at in turns)
            its["on"] = turns[max(0, expired - 1) :]
            name = _BRACKET.sub("", desk.unit_of(title))
            its |= {
                "name": "" if ticket_of.KEY.fullmatch(name) else name,
                "steps": one.get("steps", []),
                "at": world.at,
                "seen": seen + offset,
            }
            _keep_turns(its, provisional)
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


def _copied_until(old: Row, new: Row, left: float) -> float:
    if not new.get("direct") or not old.get("on") or not old["on"][-1][0]:
        return 0
    key, at = old["on"][-1]
    shift = old.get("shift", 0) - new.get("shift", 0)
    for i, (ticket, since) in enumerate(new["on"]):
        if key == ticket and since + shift == at:
            if i + 1 < len(new["on"]):
                return min(left, new["on"][i + 1][1] + shift)
            return min(left, new["seen"] + shift)
    return 0


def _incumbent(world: desk.World, who: Address, its: Row, arrived: float) -> str | None:
    if who in world.done or world.left.get(who):
        return ""
    machine, thread = who
    if machine in world.unseen or machine in world.unread or who in world.moving:
        return None
    listed = world.listed.get(machine)
    if listed is not None and (listed < arrived or machine != world.here and world.at - listed > neighbours.SILENT_S):
        return None
    source = world.tickets.get(machine, (0, {}))[1]
    proof = source.get("history", {}).get(thread)
    if source.get("unavailable") or (proof is not None and not proof):
        return None
    current: Row = source.get("threads", {}).get(thread, {})
    if current.get("helps"):
        return ""
    state = world.states.get(who)
    if not current and state not in desk.WORKS and state != "queued":
        return None if not state and listed is None else ""
    turns = its.get("on")
    if not turns:
        return None
    key, since = turns[-1]
    if not key and since == its.get("partial"):
        return None
    if not current and proof is None:
        return key
    if proof is not None and proof["on"][-1][0] != key:
        return None
    return key if key == current.get("ticket", "") else None


class _History:
    def __init__(self, world: desk.World, of: Row) -> None:
        self.on: defaultdict[str, list[tuple[Address, float, float, Row]]] = defaultdict(list)
        self.intervals: dict[Address, list[tuple[float, float, str]]] = {}
        self.offsets: dict[Address, float] = {}
        self.unconfirmed: set[str] = set()
        received = {new: old for old, new in world.moves.items()}
        for name, its in of.items():
            who = neighbours.address(name)
            if "shift" in its:
                self.offsets[who] = its["shift"]
            turns = its["on"]
            bounds = self.intervals[who] = []
            prior = received.get(who)
            target = threads.follow(world.moves, who)
            moved = target != who
            holder: Row = of.get(neighbours_list.join(target), {}) if moved else its
            target_since = world.left.get(received[target], 0) if target in received else 0
            current = _incumbent(world, target, holder, target_since)
            pending = current is None and (not moved or not holder.get("on") or holder.get("seen", holder.get("at", 0)) < target_since)
            seen = its.get("seen", its.get("at", 0))
            end = 0.0
            if moved or not current:
                end = math.nextafter(seen, math.inf) if seen else 0.0
            left = world.left.get(who, 0)
            if moved and turns and (copy := of.get(neighbours_list.join(world.moves[who]))):
                if left:
                    end = max(end, _copied_until(its, copy, left))
                else:
                    key, since = turns[-1]
                    left = next((at for other, at in copy["on"] if at > since and other != key), 0)
            if left:
                end = min(left, end or left)
            last = len(turns) - 1
            if turns and not turns[-1][0] and turns[-1][1] == its.get("partial"):
                last -= 1
            for i, (key, began) in enumerate(turns):
                if not began or not ticket_of.KEY.fullmatch(key):
                    continue
                until = end
                if i + 1 < len(turns):
                    after = turns[i + 1][1]
                    until = min(after or began, end or math.inf)
                if prior:
                    before = of.get(neighbours_list.join(prior), {})
                    arrived = world.left.get(prior, 0)
                    if not before.get("on") or not before["on"][-1][0]:
                        if not arrived and before.get("on"):
                            arrived = before["on"][-1][1]
                        if not its.get("direct") or began < arrived or began > its["direct"]:
                            continue
                    began = max(began, arrived)
                if until and until <= began:
                    continue
                if i == last and pending:
                    self.unconfirmed.add(key)
                self.on[key].append((who, began, until, its))
                start = began if i or prior else began - _EARLY_S
                stop = until or math.nextafter(seen or world.at, math.inf)
                bounds.append((start, stop, key))

    def which(self, who: Address, at: float | None, when: float) -> str:
        bounds = self.intervals.get(who, [])
        stamp = at + self.offsets[who] if at is not None and who in self.offsets else when
        i = bisect_right(bounds, stamp, key=lambda span: span[0]) - 1
        return bounds[i][2] if i >= 0 and stamp < bounds[i][1] else ""


def gather(state: Path, world: desk.World, of: Row, kept: Row, now: float) -> dict[str, Facts]:
    history = _History(world, of)
    on = history.on
    lines: defaultdict[str, list[desk.Line]] = defaultdict(list)
    asks: defaultdict[str, list[desk.Ask]] = defaultdict(list)
    read: defaultdict[str, list[readings.Reading]] = defaultdict(list)
    for line in world.lines:
        if key := line.ticket or history.which(line.sender, line.at, line.when):
            lines[key].append(line)
    for ask in world.asks:
        if world.open(ask) and (key := history.which(ask.sender, ask.at, ask.when)):
            asks[key].append(ask._replace(sender=threads.follow(world.moves, ask.sender)))
    with suppress(*readings.broken()):
        for one in sorted(readings.known(state, world, now).readings, key=lambda one: one.when):
            if one.state != readings.VOID and (key := one.ticket or history.which(one.writer, one.at, one.when)):
                read[key].append(one)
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
        held = asks[key]
        steps: list[tuple[str, bool]] = []
        for address_, began, until, about in sorted(its, key=lambda one: one[1]):
            now_ = threads.follow(world.moves, address_)
            state_ = ELSEWHERE if until else world.states.get(now_, "")
            if until and (now_ in world.done or now_ not in world.states) and address_ == now_:
                state_ = ""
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
            steps += () if until else [(text, done) for text, done in about["steps"]]
        who = [one for one in who if one.state != ELSEWHERE] or who[-1:]
        memory = kept.get(key, {})
        ready = max((line for line in said if line.ready), key=lambda line: line.when, default=None)
        before = _line(memory.get("handed"))
        if before and not before.ticket and before.sender in history.intervals and history.which(before.sender, before.at, before.when) != key:
            before = None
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
            lead=_word(world, leads, key, who, hide, history),
            pause=pause and pause.said,
            unseen=any(not one.state and one.address[0] in world.unseen for one in who),
            unconfirmed_writer=key in history.unconfirmed,
        )
    kept[RUNS] = asked
    return found


def _word(world: desk.World, leads: _Leads, key: str, who: Sequence[Who], hide: Collection[str], history: _History) -> Said | None:
    its = {one.address for one in who}
    names = {name + end for name in {key, *(one.name for one in who)} - {""} for end in ("", desk.NOTE)}
    above = {lead for one in its for lead in leads.of(one)} - its
    after = max(one.last for one in who) - QUIET_S
    said: list[Said] = []
    for one in (one for sender in its for one in leads.said[sender] if isinstance(one, desk.Ask)):
        mark = world.mark(one.id)
        if mark.over >= one.at and mark.said and history.which(one.sender, one.at, one.when) == key:
            said.append(Said(mark.first, mark.said))
    for one in (one for sender in above for one in leads.said[sender]):
        if isinstance(one, desk.Line) or world.open(one):
            to, about = threads.follow(world.moves, one.lead), threads.TICKET.findall(one.unit)
            if isinstance(one, desk.Line) and one.ticket:
                about = [one.ticket]
            if key in about or not about and any(history.which(sender, None, one.when) == key for sender in (its if one.unit in names else its & {to})):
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
