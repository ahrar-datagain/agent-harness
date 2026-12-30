import json
import re
import sqlite3
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import Final, NamedTuple, cast

from harness_core import desk, migration_view, neighbours, threads, waiting
from harness_core.desk import NOBODY, Ask, Line, World
from harness_core.errors import HarnessError
from harness_core.neighbours import Row
from harness_core.threads import Address

STEP: Final = "step"
WAKE: Final = "wake"
LATER: Final = "later"
OWNER: Final = "owner"
UNKNOWN: Final = "unknown"

SETTLED: Final = "settled"
DONE: Final = "done"
CANCELLED: Final = "cancelled"
FAILED: Final = "failed"
HELD: Final = "held"
_HELD: Final = "T3 holds back what comes for it, so a message cannot wake it"
ITSELF: Final = "itself"
ROOM_S: Final = 120
HOUR_S: Final = 3600
OLD_S: Final = 86_400
RINGS: Final = frozenset((*desk.KINDS, desk.STOPPED))
AGAIN_S: Final = 600
ANSWER_S: Final = 15


class Hears(NamedTuple):
    whom: Address | None
    how: str
    why: str
    passed: list[tuple[Address, str]]
    after: float = 0


class Dispute(NamedTuple):
    name: str
    choices: dict[str, Address]
    chosen: Address | None
    complete: bool

    def confirmation(self, lead: Address, token: str, receipt: str) -> str:
        return desk.key(json.dumps([self.name, lead, token]), receipt)


@dataclass
class _Known:
    heirs: dict[Address, tuple[float, Address]] = field(default_factory=dict[Address, tuple[float, Address]])
    disputes: dict[Address, Dispute] = field(default_factory=dict[Address, Dispute])
    returned: set[tuple[Address, str]] = field(default_factory=set[tuple[Address, str]])
    olds: dict[Address, list[Address]] = field(default_factory=lambda: defaultdict[Address, list[Address]](list))
    words: dict[Address, tuple[float, Address, list[Address]]] = field(default_factory=dict[Address, tuple[float, Address, list[Address]]])
    began: dict[Address, Address] = field(default_factory=dict[Address, Address])
    project_desks: set[Address] = field(default_factory=set[Address])
    whole: set[Address] = field(default_factory=set[Address])
    captains: set[Address] = field(default_factory=set[Address])
    awaiting_moves: set[str] = field(default_factory=set[str])
    subjects: dict[Address, str] = field(default_factory=dict[Address, str])
    tickets: dict[tuple[str, str], set[Address]] = field(default_factory=lambda: defaultdict(set))
    inferred: set[Address] = field(default_factory=set[Address])
    unassigned: set[Address] = field(default_factory=set[Address])
    reports: dict[Address, Address] = field(default_factory=dict[Address, Address])
    redirected: bool = False
    leads: dict[Address, Address] = field(default_factory=dict[Address, Address])
    inherited: set[tuple[Address, Address]] = field(default_factory=set[tuple[Address, Address]])
    unclear: dict[Address, set[Address]] = field(default_factory=lambda: defaultdict(set))
    below: tuple[Address, dict[Address, bool]] = field(default_factory=lambda: (NOBODY, {}))
    hands: dict[tuple[Address, str, str], str] = field(default_factory=dict[tuple[Address, str, str], str])
    desks: set[Address] = field(default_factory=set[Address])
    came: dict[Address, float] = field(default_factory=dict[Address, float])
    read: dict[str, float] = field(default_factory=dict[str, float])


def _now(world: World, address: Address) -> Address:
    return threads.follow(world.moves, address) if address in world.moves else address


def _disputes(world: World, known: _Known) -> set[tuple[Address, Address]]:
    claims: defaultdict[Address, list[tuple[Address, Address]]] = defaultdict(list)
    latest: dict[Address, float] = {}
    retired: set[tuple[Address, Address]] = set()
    project_leads: set[Address] = set()
    known.returned = {(_now(world, owner), target) for owner, target in world.returned.values()}
    for when, source, target in world.heirs:
        old = _now(world, source)
        if desk.is_project(source):
            project_leads.add(_now(world, target))
        elif source[0] != desk.PART and old != _now(world, target):
            if world.returned and (at := world.claimed_at.get((source, target))):
                back = world.returned.get(desk.claim_id(source, target, at))
                if back and _now(world, back[0]) == old and back[1] == desk.key(*target):
                    retired.add((source, target))
                    continue
            claims[old].append((source, target))
            latest[old] = max(latest.get(old, 0), when)
    for old, rows in claims.items():
        if len(rows) < 2 or len({_now(world, new) for _, new in rows}) < 2:
            continue
        identities = sorted((source, target, world.claimed_at.get((source, target), 0)) for source, target in rows)
        name = desk.HANDOVER + desk.key("claims", json.dumps(identities))
        choices = {desk.key(name, "\t".join(target)): _now(world, target) for _, target in rows}
        complete = len(rows) == len(choices) == 2 and all(at > 0 for _, _, at in identities)
        decisions = world.decisions.get(name, set())
        case = Dispute(name, choices, None, complete)
        if complete and len(decisions) == 1 and old not in project_leads:
            by, answer = next(iter(decisions))
            choice, _, proof = answer.partition(" ")
            receipt, _, check = proof.partition(" ")
            if (
                by[1]
                and _now(world, by) not in {old, *choices.values()}
                and re.fullmatch("[0-9a-f]{16}", receipt)
                and check == case.confirmation(by, choice, receipt)
            ):
                case = case._replace(chosen=choices.get(choice))
        known.disputes[old] = case
        if not case.chosen:
            known.heirs[old] = latest[old], (name, "")
    return retired


def disputes(world: World) -> dict[Address, Dispute]:
    return _known(world).disputes


def _known(world: World) -> _Known:
    if world.known is not None:
        return cast(_Known, world.known)
    found = _Known()

    def there(who: Address, when: float) -> None:
        if when:
            found.came[who] = min(found.came.get(who, when), when)

    for old, new in world.moves.items():
        there(new, world.left.get(old, 0))
        if (now := _now(world, old)) != old:
            found.olds[now].append(old)
    retired = _disputes(world, found)
    for when, old, new in sorted(world.heirs):
        there(new, when)
        if (old, new) in retired:
            continue
        old, new = _now(world, old), _now(world, new)
        if old == new or (old in found.disputes and found.disputes[old].chosen != new):
            continue
        if new not in found.disputes or found.disputes[new].chosen:
            found.heirs.pop(new, None)
        found.heirs[old] = when, new
    for part in found.heirs:
        if not desk.is_project(part):
            continue
        lead = found.heirs[part][1]
        while lead[1] and lead not in found.project_desks:
            found.project_desks.add(lead)
            if lead not in found.heirs:
                break
            lead = found.heirs[lead][1]
    for old, lead in world.led.items():
        now = _now(world, old)
        if found.leads.get(now, NOBODY) == NOBODY:
            found.leads[now] = lead
        there(lead, world.noted.get(old, 0))
    found.leads.update(dict.fromkeys(found.project_desks, NOBODY))
    found.began = {**found.leads}
    whole = found.whole = found.project_desks - found.heirs.keys()
    world.known = found
    for when, who, lead, before in sorted(world.words):
        now, lead = _now(world, who), _now(world, lead)
        if now in whole or now == whose(world, lead):
            continue
        previous = found.words.get(now)
        olds = previous[2] if previous else []
        if previous:
            olds.append(previous[1])
        if before != NOBODY:
            olds.append(before)
        found.words[now] = when, lead, olds
        there(lead, when)
    for writer, (_, lead, _) in found.words.items():
        found.leads[writer] = lead
    found.desks.update(whose(world, lead) for lead in set(found.leads.values()))

    def assigned(writer: Address, lead: Address) -> None:
        if found.leads.get(writer) != lead:
            found.below = NOBODY, {}
            found.leads[writer] = lead
            found.desks.add(whose(world, lead))

    reports = [*world.past]
    for line in world.lines:
        to = line.original or line.lead
        there(to, line.when)
        if line.ready and line.tip and line.route:
            found.hands[_now(world, line.sender), line.unit, line.tip] = line.route
        if not line.route:
            reports.append((line.when, line.sender, to))
        elif line.route == desk.ONCE and _matches(world, line.sender, to) is None:
            found.unclear[_now(world, line.sender)].add(whose(world, to))
    for _, sender, to in reports:
        writer, holder = _now(world, sender), whose(world, to)
        if writer in found.words or to == NOBODY or to[0] == desk.PART:
            continue
        match = _matches(world, sender, to)
        if match is None:
            found.unclear[writer].add(holder)
        if match is not False and holder != _now(world, to):
            found.inherited.add((holder, writer))
    for when, sender, to in sorted(reports):
        now = _now(world, sender)
        if (now not in found.words or when <= found.words[now][0]) and names(world, sender, to):
            found.reports[now] = to
            if now not in found.words:
                assigned(now, to)
        there(to, when)
    for ask in sorted(world.asks, key=lambda one: -one.when):
        if ask.kind not in desk.KINDS:
            continue
        to = ask.original or ask.lead
        now = _now(world, ask.sender)
        if not ask.route and ask.kind == desk.WORD and now not in found.leads and names(world, ask.sender, to):
            assigned(now, to)
        there(to, ask.when)
    for now, (_, lead, olds) in found.words.items():
        earlier = [found.began.get(now, NOBODY), found.reports.get(now, NOBODY)]
        olds[:] = reversed(dict.fromkeys(reversed([*earlier, *olds])))
        found.leads[now] = lead
    if whole:
        _subjects(world, found)
    for what, mark in world.marks.items():
        name, _, by = what.partition(".")
        if by:
            found.read[name] = max(found.read.get(name, 0), mark.seen)
    found.desks.update(_now(world, lead) for lead in set(found.leads.values()))
    found.desks.update(_now(world, lead) for lead in set(world.led.values()))
    for one in (*world.lines, *world.asks):
        original = one.original or one.lead
        found.desks.add(_now(world, original))
        if one.lead != original or (one.route == desk.FOLLOW and _now(world, one.sender) in found.project_desks):
            found.redirected = True
    found.desks.update(_now(world, new) for _, _, new in world.heirs)
    found.desks.update(_now(world, x.lead) for x in world.words)
    return found


def _listed(world: World, who: Address, *, captain: bool = False) -> bool:
    present = who in world.states or (captain and world.rested.get(who) in ("completed", FAILED))
    return present and who not in world.done and who not in world.children and who not in world.moves and whose(world, who) == who


def _listed_at(world: World, who: Address) -> float:
    machine = who[0]
    if world.trouble or machine in world.unread or machine in world.lost or world.machines.get(machine, "unknown"):
        return 0
    listed = world.listed.get(machine, 0)
    if not (machine == world.here and world.fresh):
        listed = min(listed, world.told.get(machine, ("", listed))[1])
    return listed


def _recent(world: World, who: Address) -> bool:
    return (listed := _listed_at(world, who)) > 0 and -ROOM_S <= world.at - listed <= neighbours.SILENT_S


def _current(world: World, who: Address) -> bool:
    return _recent(world, who) and _listed(world, who) and who not in world.moving


def _awaiting_moves(world: World, known: _Known) -> set[str]:
    repos: set[str] = set()
    leads_without_repos: set[Address] = set()
    for who, old in known.olds.items():
        if who in world.states or who in world.rested or who in world.done or who in known.heirs:
            continue
        lead = leads(world, who)
        if not lead or lead not in known.whole:
            continue
        left = max(
            (world.left.get(address, 0) for address in old if address in world.moved),
            default=None,
        )
        if left is None:
            continue
        room = 0 if who[0] == world.here else ROOM_S
        if left and _listed_at(world, who) >= left + room:
            continue
        if (
            not world.trouble
            and who not in world.moving
            and world.listed_before_silence.get(who[0], 0) >= left + room
            and any(world.moved.get(address) == who for address in old)
            and all(world.left.get(address, 0) > 0 for address in old if address in world.moved)
        ):
            continue
        if places := _place(world, who)[1]:
            repos.update(repo for repo in places if whose(world, (desk.PART, repo)) == lead)
        else:
            leads_without_repos.add(lead)
    if leads_without_repos:
        repos.update(part[1] for part in known.heirs if desk.is_project(part) and whose(world, part) in leads_without_repos)
    return repos


def _trailing_tickets(part: str) -> tuple[str, set[str]]:
    name, opening, tail = part.rpartition("(")
    if not opening or not tail.endswith(")"):
        return part, set()
    prefix = ""
    keys: set[str] = set()
    for item in tail[:-1].split(","):
        key = item.strip()
        if key.isdecimal():
            key = f"{prefix}-{key}"
        if not threads.TICKET.fullmatch(key):
            return part, set()
        keys.add(key)
        prefix = key.partition("-")[0]
    return name.rstrip(), keys


def _tickets(world: World, who: Address, title: str) -> set[str]:
    shift, data = world.tickets.get(who[0], (0.0, {}))
    row = data.get("threads", {}).get(who[1])
    keys: set[str] = set()
    if row and not row.get("helps") and 0 < row.get("since", 0) + shift <= world.at:
        keys.add(row["ticket"])
    if match := threads.TICKET.match(desk.heading(title)):
        keys.add(match[0])
    if "(" in title:
        for part in title.split(" · "):
            keys.update(_trailing_tickets(part)[1])
    return keys


def _subjects(world: World, known: _Known) -> None:
    from harness_core import goes_on, readings

    names: dict[tuple[str, str], set[Address]] = defaultdict(set)
    projects: set[Address] = set()
    captains = known.captains
    for who, (title, _) in world.titles.items():
        head, _, rest = title.partition(" · ")
        if head.casefold() != "captain" or who in known.whole or not _listed(world, who, captain=True):
            continue
        lead = leads(world, who)
        if not lead or lead not in known.whole:
            continue
        repos = _place(world, who)[1]
        subject = subject_name(rest)
        if not subject or subject.endswith("…") or not repos:
            continue
        if any(whose(world, (desk.PART, repo)) != lead for repo in repos):
            continue
        if who not in known.words and whose(world, known.began.get(who, NOBODY)) != lead:
            continue
        projects.add(lead)
        captains.add(who)
        keys = _tickets(world, who, title)
        for repo in repos:
            names[repo, subject.casefold()].add(who)
            for ticket in keys:
                known.tickets[repo, ticket].add(who)
        if _current(world, who) and _current(world, lead) and who not in world.queue_held and reach(world, who).how in (STEP, WAKE):
            known.subjects[who] = subject
    if not projects:
        return
    known.awaiting_moves = _awaiting_moves(world, known)
    for owners in names.values():
        if len(owners) > 1:
            for who in owners:
                known.subjects.pop(who, None)
    pending: dict[Address, tuple[Address, Collection[str], str, set[str]]] = {}
    uncertain: set[tuple[str, str, Address]] = set()
    for who, (title, _) in world.titles.items():
        if who in captains or who in known.whole or not _listed(world, who):
            continue
        lead = leads(world, who)
        if not lead or (lead not in projects and lead not in captains):
            continue
        if who not in known.words and whose(world, known.began.get(who, NOBODY)) != lead:
            continue
        if title.casefold().startswith("captain · ") or who[1].startswith(readings.OURS) or goes_on.reads(title):
            continue
        repos = _place(world, who)[1]
        keys = _tickets(world, who, title)
        if lead in captains:
            certain = len(keys) == 1 and _current(world, who)
            for repo in set(repos).intersection(_place(world, lead)[1]):
                for ticket in keys:
                    if certain:
                        known.tickets[repo, ticket].add(lead)
                    else:
                        uncertain.add((repo, ticket, lead))
        elif who not in known.words and who not in known.reports and _current(world, who):
            pending[who] = lead, repos, title, keys
    for repo, ticket, captain in uncertain:
        owners = known.tickets[repo, ticket]
        if captain not in owners:
            owners.add(NOBODY)
    for who, (lead, repos, title, keys) in pending.items():
        if not known.awaiting_moves.isdisjoint(repos):
            known.unassigned.add(who)
            continue
        tagged = title.partition(" · ")[0].casefold() == "writer"
        subject, _ = _trailing_tickets(desk.heading(title))
        matched = {owner for repo in repos for owner in names.get((repo, subject.casefold()), ())}
        if not tagged and not matched and len(keys) == 1:
            if owner := for_ticket(world, lead, repos, next(iter(keys))):
                matched.add(owner)
        if len(matched) != 1 or any(whose(world, (desk.PART, repo)) != lead for repo in repos):
            known.unassigned.add(who)
            continue
        captain = next(iter(matched))
        if captain not in known.subjects or leads(world, captain) != lead:
            known.unassigned.add(who)
            continue
        known.words[who] = 0, captain, [lead]
        known.inferred.add(who)
        known.leads[who] = captain
        known.desks.add(captain)
    known.below = NOBODY, {}


def subjects(world: World, lead: Address, repos: Collection[str] = ()) -> dict[Address, str]:
    lead = _now(world, lead)
    project = set(repos or _place(world, lead)[1])
    if not project or any(whose(world, (desk.PART, repo)) != lead for repo in project):
        return {}
    return {who: subject for who, subject in _known(world).subjects.items() if leads(world, who) == lead and not project.isdisjoint(_place(world, who)[1])}


def subject_name(rest: str) -> str:
    return _trailing_tickets(rest.partition(" · ")[0].strip())[0]


def unavailable(world: World, lead: Address, repos: set[str], subjects: Mapping[Address, str]) -> tuple[dict[str, str], bool]:
    known = _known(world)
    statuses: dict[str, str] = {}
    closed: set[str] = set()
    unclear = False
    for who, (title, _) in world.titles.items():
        if who in subjects or not title.casefold().startswith("captain · "):
            continue
        places = _place(world, who)[1]
        if not places:
            unclear |= leads(world, who) == lead
            continue
        if repos.isdisjoint(places):
            continue
        subject = subject_name(title.partition(" · ")[2])
        if (
            not subject
            or subject.endswith("…")
            or not repos.issuperset(places)
            or who in world.children
            or who in world.done
            or who in world.moving
            or who in world.queue_held
            or world.now(who) != who
            or not _recent(world, who)
            or leads(world, who) != lead
            or (who not in known.words and whose(world, known.began.get(who, NOBODY)) != lead)
        ):
            unclear = True
        elif world.states.get(who) == FAILED:
            statuses[subject] = FAILED
        elif world.rested.get(who) in ("completed", FAILED):
            statuses[subject] = "settled by T3"
        elif who[0] == world.here and world.fresh and who not in world.states and who not in world.rested:
            closed.add(subject)
        else:
            unclear = True
    if closed:
        current = {name.casefold() for name in (*subjects.values(), *statuses)}
        statuses.update({name: "closed" for name in closed if name.casefold() not in current})
    return statuses, unclear


def for_subject(world: World, lead: Address, repos: set[str], subject: str) -> Address | None:
    if not _current(world, lead) or lead in world.queue_held or reach(world, lead).how not in (STEP, WAKE):
        return None
    known = _known(world)
    if not repos.isdisjoint(known.awaiting_moves or _awaiting_moves(world, known)):
        return None
    wanted, _ = _trailing_tickets(subject.strip())
    if (
        wanted != subject.strip()
        or wanted.endswith("…")
        or " · " in wanted
        or threads.TICKET.fullmatch(wanted)
        or (wanted and threads.one_line(f"CAPTAIN · {wanted} ·") != f"CAPTAIN · {wanted} ·")
    ):
        return None
    matches: set[Address] = set()
    for who, (title, _) in world.titles.items():
        head, _, rest = title.partition(" · ")
        if head.casefold() != "captain" or who in world.children or who in known.whole or world.now(who) != who:
            continue
        name = subject_name(rest)
        if wanted and name.casefold() != wanted.casefold():
            continue
        places = _place(world, who)[1]
        if not repos.isdisjoint(places) or (not places and leads(world, who) == lead):
            matches.add(who)
    if not matches:
        return NOBODY if wanted else None
    if len(matches) != 1:
        return None
    captain = next(iter(matches))
    if captain not in subjects(world, lead, repos):
        return None
    return captain


def for_ticket(world: World, lead: Address, repos: Collection[str], ticket: str) -> Address | None:
    known = _known(world)
    if not known.awaiting_moves.isdisjoint(repos):
        return None
    owners = {who for repo in repos for who in known.tickets.get((repo, ticket), ())}
    if len(owners) != 1 or any(whose(world, (desk.PART, repo)) != lead for repo in repos):
        return None
    owner = next(iter(owners))
    return owner if owner in known.subjects and leads(world, owner) == lead else None


def subject_captain(world: World, writer: Address) -> Address | None:
    lead = leads(world, writer)
    if lead in _known(world).subjects and not set(_place(world, _now(world, writer))[1]).isdisjoint(_place(world, lead)[1]):
        return lead
    return None


def captain_hold(world: World, sender: Address, to: Address) -> bool:
    known = _known(world)
    captain, writer = whose(world, sender), whose(world, to)
    if captain not in known.captains or to == NOBODY or to[0] == desk.PART:
        return False
    if writer in known.whole:
        return False
    return above(world, captain, writer) or (writer not in world.states and not_known(world, writer))


def started_by(world: World, writer: Address) -> Address | None:
    return _known(world).began.get(_now(world, writer))


def missing_subject(world: World, writer: Address) -> bool:
    return _now(world, writer) in _known(world).unassigned


def new_subject(world: World, writer: Address) -> bool:
    return _now(world, writer) in _known(world).inferred


def by_name(world: World, x: Address) -> Address | None:
    known, now = _known(world), _now(world, x)
    word = known.words.get(now)
    named = word[1] if word else known.reports.get(now)
    return whose(world, named) if named else None


def _place(world: World, address: Address) -> tuple[str, Collection[str]]:
    current = _now(world, address)
    title = ""
    for who in (address, current, *_known(world).olds.get(current, ())):
        project, saved = world.origins.get(who, ("", ()))
        title = title or world.projects.get(who) or project
        if repos := world.repos.get(who) or saved:
            return title, repos
    return title, ()


def _shared(world: World, a: Address, b: Address) -> bool | None:
    project, repos = _place(world, a)
    other, theirs = _place(world, b)
    if repos and theirs:
        return not set(repos).isdisjoint(theirs)
    return project == other if project and other else None


def together(world: World, mine: Address, to: Address) -> bool:
    return _shared(world, mine, to) is True


def _outside(world: World, lead: Address, to: Address) -> bool:
    if lead not in _known(world).project_desks:
        return False
    owner = whose(world, lead)
    return owner != to and not any(whose(world, (desk.PART, repo)) == owner for repo in _place(world, to)[1])


def _succeeds(world: World, to: Address, old: Address) -> bool:
    heirs, who = _known(world).heirs, _now(world, old)
    seen: set[Address] = set()
    while who not in seen and who != NOBODY:
        if who == to:
            return True
        seen.add(who)
        if who not in heirs:
            break
        who = heirs[who][1]
    return False


def _matches(world: World, sender: Address, to: Address) -> bool | None:
    known, writer, recipient = _known(world), _now(world, sender), _now(world, to)
    if _succeeds(world, recipient, known.began.get(writer, NOBODY)):
        return True
    if (word := known.words.get(writer)) and any(_succeeds(world, recipient, old) for old in (word[1], *word[2])):
        return True
    return _shared(world, sender, to)


def above(world: World, lead: Address, writer: Address) -> bool:
    known, holder = _known(world), whose(world, lead)
    if holder not in known.desks:
        return False
    checking, answers = known.below
    if checking != holder:
        answers = {}
        known.below = holder, answers
    seen: set[Address] = set()
    who = _now(world, writer)
    while who not in seen and who not in answers:
        seen.add(who)
        up = leads(world, who)
        if up is None or up == holder:
            below = up == holder
            break
        who = up
    else:
        below = answers.get(who, False)
    answers.update(dict.fromkeys(seen, below))
    return below


def over(world: World, lead: Address, who: Address) -> bool:
    if above(world, lead, who):
        return True
    repos = _place(world, who)[1] or world.handed_in.get(world.now(who), ())
    return bool(repos) and whose(world, belongs(world, repos)) == whose(world, lead)


def uncertain(world: World, mine: Address, to: Address | None) -> bool:
    known = _known(world)
    if not to:
        writer = _now(world, mine)
        return writer not in known.words and bool(known.unclear.get(writer))
    return whose(world, mine) in known.unclear.get(_now(world, to), ()) or _matches(world, mine, to) is None


def names(world: World, mine: Address, to: Address) -> bool:
    known, writer, recipient = _known(world), _now(world, mine), _now(world, to)
    if writer in known.whole or recipient == NOBODY or recipient[0] == desk.PART:
        return False
    holder, target = whose(world, mine), whose(world, to)
    if holder == target or (holder, recipient) in known.inherited or holder in known.unclear.get(recipient, ()):
        return False
    if whose(world, known.began.get(recipient, NOBODY)) == holder:
        return False
    if above(world, mine, recipient) or (target != recipient and above(world, mine, target)):
        return False
    return _matches(world, mine, to) is True


def answers(world: World, mine: Address, to: Address) -> bool:
    from harness_core.leading import reads

    known = _known(world)
    sender, recipient = whose(world, mine), whose(world, to)
    if recipient in known.subjects:
        return sender in known.subjects and leads(world, sender) == leads(world, recipient)
    starter, other = (known.began.get(_now(world, x), NOBODY) for x in (mine, to))
    if starter == NOBODY or not same(world, starter, other):
        return False
    lead = {whose(world, by) for x, by in known.leads.items() if not reads(x, world.titles.get(x, ("",))[0])}
    return lead.isdisjoint((sender, recipient))


def default_lead(world: World, mine: Address, last: Address | None, began: Address | None) -> Address | None:
    if began and mine not in world.led:
        world.led[mine], world.known = began, None
        bring(world)
    if last and not by_name(world, mine) and names(world, mine, last):
        lead = whose(world, last)
    else:
        lead = _above(world, _now(world, mine), None)
    if lead and desk.pending_handover(lead):
        return next(old for old, dispute in disputes(world).items() if dispute.name == lead[0])
    return lead


def brought(world: World, x: Address, lead: Address, when: float, asks: bool = False, *, route: str = "", unit: str = "", tip: str = "") -> Address:
    known, writer = _known(world), _now(world, x)
    word = known.words.get(writer)
    if tip:
        route = known.hands.get((writer, unit, tip), route)
    if route == desk.ONCE or lead[0] == desk.PART:
        return lead
    if not word:
        named = known.reports.get(writer)
        if named and route == desk.FOLLOW:
            return named
        if route == desk.FOLLOW and _outside(world, writer, whose(world, lead)):
            return NOBODY
        return lead
    _, to, olds = word
    if route == desk.FOLLOW or lead == NOBODY:
        return to
    if any(_succeeds(world, _now(world, lead), old) for old in olds):
        return to
    return to if not asks and names(world, x, lead) else lead


def bring(world: World) -> None:
    if not world.words:
        known = _known(world)
        if not known.words and not known.reports and not known.redirected:
            return

    @cache
    def goes(sender: Address, lead: Address, asks: bool, route: str) -> Address:
        return brought(world, sender, lead, world.at, asks, route=route)

    def deliver[T: (Line, Ask)](one: T) -> T:
        original = one.original or one.lead
        to = goes(one.sender, original, isinstance(one, Ask), one.route)
        if to == one.lead:
            return one
        return one._replace(lead=to, original=original)

    world.lines = [deliver(one) for one in world.lines]
    world.asks = [deliver(one) if one.kind in desk.KINDS else one for one in world.asks]


def may_lead(world: World, mine: Address) -> bool:
    return _now(world, mine) in _known(world).desks


def whose(world: World, x: Address, at: float | None = None) -> Address:
    return _heir(_known(world).heirs, _now(world, x), at)


def _heir(heirs: Mapping[Address, tuple[float, Address]], now: Address, at: float | None) -> Address:
    if now not in heirs:
        return now
    first, seen = now, {now}
    while (then := heirs.get(now)) and (at is None or now[0] == desk.PART or at <= then[0]):
        if then[1] in seen:
            return first
        seen.add(now := then[1])
    return now


def same(world: World, a: Address, b: Address) -> bool:
    return _now(world, a) == _now(world, b)


def before(world: World, me: Address) -> list[Address]:
    known, mine = _known(world), _now(world, me)
    theirs = [old for old in known.heirs if whose(world, old) == mine != old]
    return [one for old in theirs for one in (old, *known.olds.get(old, ()))]


def _above(world: World, who: Address, at: float | None) -> Address | None:
    leads_ = _known(world).leads
    seen = {who}
    while (lead := leads_.get(who)) and lead != NOBODY:
        if (up := whose(world, lead, at)) not in seen:
            return up
        at = None
        if (who := _now(world, lead)) in seen:
            return NOBODY
        seen.add(who)
    return lead


def leads(world: World, x: Address, at: float | None = None) -> Address | None:
    lead = _above(world, _now(world, x), at)
    return lead if lead != NOBODY else None


def not_known(world: World, x: Address) -> bool:
    return _above(world, _now(world, x), None) is None


def _stands(world: World, who: Address, *, returning: bool = False) -> tuple[str, str]:
    machine = who[0]
    if trouble := world.machines.get(machine, "it was never heard"):
        return UNKNOWN, f"Its machine can't say right now how it is: {trouble}"
    state = world.states.get(who, world.rested.get(who))
    if state is None:
        came = max(_known(world).came.get(who, 0), world.alive.get(who, 0))
        room = 0 if machine == world.here else ROOM_S
        if came and world.listed.get(machine, world.at) < came + room:
            return UNKNOWN, "It is new there, and its machine hasn't said yet how it is"
        return "", SETTLED
    if state in threads.BY_HAND:
        return "", CANCELLED
    if who in world.rested and who in _known(world).captains:
        return "", SETTLED
    if who in world.done and not (returning and state in ("completed", threads.WAITS)):
        return "", DONE
    if who in world.moving:
        return STEP, "It waits for a click to move, so send nothing until it arrives"
    if state == threads.WAITS:
        return STEP, "It waits for a person, and reads this after the answer"
    if state in desk.WORKS:
        return STEP, "It works, and reads this between two steps"
    if who in world.queue_held:
        return LATER, _HELD
    if state == "queued":
        return STEP, "Its turn begins in a moment, and reads this"
    if state in threads.RESTS:
        return WAKE, "It rests, and a message wakes it"
    if state == "failed":
        return LATER, "Its own last turn ended with an error, so it hears this once it goes on"
    return UNKNOWN, f"This harness doesn't know what `{threads.one_line(state, 40)}` means"


def belongs(world: World, repos: Collection[str], about: str = "") -> Address:
    its = [(desk.PART, repo) for repo in sorted(repos)]
    said = _known(world).heirs
    if led := [one for one in its if one in said]:
        return max(led, key=lambda one: said[one][0])
    return (desk.PART, about) if about else its[0] if its else desk.HARNESS


def _how(world: World, who: Address, me: Address | None, waited: float) -> tuple[str, str]:
    how, why = ("", ITSELF) if who == me else _stands(world, who)
    if how == LATER and min(waited, world.at - world.last.get(who, 0)) >= HOUR_S:
        return "", HELD if why == _HELD else FAILED
    return how, why


def _unled(world: World, one: Address, me: Address | None = None, waited: float = 0) -> str:
    who = whose(world, one)
    if one == desk.HARNESS or who == one and one[1] in desk.PARTS:
        return ""
    if who == one:
        return f"nobody has said who leads {called(world, one)}"
    how, why = _how(world, who, me, waited)
    return "" if how else f"whoever leads {called(world, one)} {desk.GONE.get(why, 'is that thread itself')}"


def called(world: World, one: Address) -> str:
    if one[1] in desk.PARTS:
        return f"our {one[1]}"
    names = Counter(world.projects[who] for who, its in world.repos.items() if one[1] in its and world.projects.get(who))
    return max(sorted(names), key=names.__getitem__, default="") or f"the project with the first commit {one[1][:8]}"


def _whole(world: World, one: Address, me: Address | None, waited: float) -> Hears:
    passed: list[tuple[Address, str]] = []
    for there in dict.fromkeys((one, desk.HARNESS)):
        if (who := whose(world, there)) == there:
            continue
        if desk.pending_handover(who):
            return Hears(None, UNKNOWN, "The project handover is disputed.", [])
        how, why = _how(world, who, me, waited)
        if how:
            return Hears(who, how, why, passed)
        passed.append((who, why))
        if me and desk.is_thread(me) and desk.is_project(there):
            break
    return Hears(None, OWNER, "Nobody else can hear it", passed, _patience(passed))


def _patience(passed: Collection[tuple[Address, str]]) -> float:
    return HOUR_S if any(why == CANCELLED for _, why in passed) else 0


def instead(world: World, one: Line | Ask) -> str:
    if one.lead[0] != desk.PART or not (why := _unled(world, one.lead, waited=world.at - one.when)):
        return ""
    return f"This comes to you because {why}. Whoever does says it once, in their own thread: `{desk.LEADS}`"


def _lead_text(world: World, mine: Address) -> str:
    if not (repos := world.repos.get(mine)):
        return ""
    one = belongs(world, repos)
    who, name = whose(world, one), called(world, one)
    if desk.pending_handover(who):
        return f"The handover of {name} is disputed. An independent owner designation is needed."
    if who == one:
        return f"Nobody has said who leads all of {name}. Whoever does says it once, in their own thread: `{desk.LEADS}`."
    if who == mine:
        return f"You lead all of {name}."
    title = threads.one_line(world.titles.get(who, ("",))[0] or who[1], 80)
    return f'"{title}" leads all of {name}{", but " + why if (why := _unled(world, one)) else ""}.'


def says(world: World, mine: Address) -> str:
    lines = [_lead_text(world, mine)]
    for old, case in disputes(world).items():
        if case.chosen or (mine not in (old, *case.choices.values()) and set(_place(world, old)[1]).isdisjoint(world.repos.get(mine, ()))):
            continue
        lines.append(f"Conflicting handovers of {old[1]}. Check with `harness desk take-over {old[1]} --at {old[0]} --keep`.")
    return " ".join(filter(None, lines))


def all_led(world: World) -> list[str]:
    said = {one: whose(world, one) for one in _known(world).heirs if desk.is_project(one)}
    out = {f'{called(world, one)}: "{threads.one_line(world.titles.get(who, ("",))[0] or who[1], 80)}"' for one, who in said.items() if who[1]}
    out.update(f"Conflicting handovers of {old[1]} on {old[0]} remain pending." for old, case in disputes(world).items() if not case.chosen)
    nobody = (
        []
        if desk.HARNESS in said
        else [f"Nobody has said who leads the harness, so nobody reads its warnings. Whoever does says it in their own thread: `{desk.LEADS}`."]
    )
    return [*nobody, *([f"Who leads what: {'; '.join(sorted(out))}."] if out else [])]


def unsaid(world: World, mine: Address) -> bool:
    return bool(repos := world.repos.get(mine)) and whose(world, one := belongs(world, repos)) == one


def another_leads(world: World, mine: Address) -> bool:
    repos = world.repos.get(mine)
    who = whose(world, belongs(world, repos)) if repos else mine
    return who != mine and who[0] == world.here and bool(_stands(world, who)[0])


_NOT_KNOWN: Final = "Nobody knows who gave it its work"
YOU_LEAD: Final = "you lead there"


def _up(world: World, who: Address | None, me: Address | None, waited: float) -> Hears:
    seen, passed = set[Address](), list[tuple[Address, str]]()
    while who != NOBODY:
        if passed and me and _outside(world, me, who or NOBODY):
            break
        if who is None:
            place = me or (passed[-1][0] if passed else None)
            one = belongs(world, world.repos.get(place, ()) if place else ())
            if me and whose(world, one) == me:
                break
            found = _whole(world, one, me, waited)
            there = _unled(world, one, me, waited) or (YOU_LEAD if found.whom else "nobody has said who leads the harness")
            return found._replace(why=f"{_NOT_KNOWN}, and {there}. {found.why}", passed=[*passed, *found.passed])
        if who in seen:
            break
        seen.add(who)
        how, why = _how(world, who, me, waited)
        if how:
            return Hears(who, how, why, passed)
        passed.append((who, why))
        who = _above(world, who, None)
    why = "Nobody else can hear it" if passed else "Nobody else leads it"
    return Hears(None, OWNER, why, passed, _patience(passed))


def hears(world: World, lead: Address, at: float | None = None, x: Address | None = None, waited: float = 0, *, hold: bool = False) -> Hears:
    me = _now(world, x) if x else None
    if lead[0] == desk.PART:
        return _whole(world, lead, me, waited)
    who = whose(world, lead, at) if lead != NOBODY else NOBODY
    if desk.pending_handover(who):
        return Hears(None, UNKNOWN, "The handover is disputed.", [])
    found = _up(world, who, me, waited)
    if hold and me and found.passed and captain_hold(world, me, lead):
        return Hears(whose(world, me), STEP, ITSELF, [])
    if not found.whom and me and (word := _known(world).words.get(me)) and who == whose(world, word[1]):
        seen = {me, who, *(one for one, _ in found.passed)}
        for previous in reversed(word[2]):
            other = whose(world, previous)
            if other != NOBODY and other not in seen:
                seen.add(other)
                before = _up(world, other, me, waited)
                if before.whom and not any(_outside(world, place, before.whom) for place, _ in found.passed):
                    return before._replace(passed=[*found.passed, *before.passed])
    return found


def of(world: World, x: Address, at: float | None = None, waited: float = 0) -> Hears:
    me = _now(world, x)
    lead = _known(world).leads.get(me)
    if lead and lead != NOBODY:
        return hears(world, lead, at, me, waited)
    return _up(world, lead, me, waited)


def also(world: World, giver: Address, x: Address) -> bool:
    if subject_captain(world, x):
        return False
    who = whose(world, giver)
    owner = _now(world, x)
    if owner not in _known(world).project_desks:
        owner = leads(world, x) or NOBODY
        if owner == NOBODY and (repos := _place(world, x)[1]):
            owner = whose(world, belongs(world, repos))
    if _outside(world, owner, who):
        return False
    return hears(world, giver, x=x).whom == who != of(world, x).whom


def recipient(world: World, one: Line | Ask) -> Address:
    known = _known(world)
    if one.route != desk.FOLLOW or not (known.disputes or known.returned):
        return one.lead
    parent = _now(world, known.leads.get(_now(world, one.sender), NOBODY))
    case = known.disputes.get(parent)
    if case and _now(world, one.lead) in case.choices.values():
        if not case.chosen:
            return one.lead
    elif not known.returned or (parent, desk.key(*one.lead)) not in known.returned:
        return one.lead
    if isinstance(one, Line) and not one.ready and world.read(one, one.lead):
        return one.lead
    return parent


def news(world: World, one: Line | Ask) -> Hears:
    waited = world.at - one.when
    if one.lead == NOBODY:
        return of(world, one.sender, waited=waited)
    hold = isinstance(one, Ask) and one.kind == desk.DONT
    return hears(world, recipient(world, one), x=one.sender, waited=waited, hold=hold)


def nobody_yet(world: World, one: Line | Ask) -> bool:
    found = news(world, one)
    if not found.whom:
        return not (one.lead == NOBODY and one.original and has_read(world, one, NOBODY))
    late = isinstance(one, Ask) and one.kind in RINGS and world.at - one.when >= HOUR_S
    return late and found.how in (WAKE, UNKNOWN) and not has_read(world, one, found.whom)


def return_to(world: World, who: Address, waited: float = 0) -> Address:
    who = _now(world, who)
    how, _ = _stands(world, who, returning=True)
    if (not how or how == LATER) and leads(world, who):
        found = of(world, who, waited=waited)
        if found.whom:
            return found.whom
        if any(place in _known(world).whole for place, _ in found.passed):
            return who
        passed = [who, *(x for x, _ in found.passed)]
        for place in passed:
            if repos := world.repos.get(place):
                return _whole(world, belongs(world, repos), who, waited).whom or who
    return who


def reach(world: World, x: Address, *, returning: bool = False) -> Hears:
    who = _now(world, x)
    how, why = _stands(world, who, returning=returning)
    if why == _HELD or why == CANCELLED and who in world.queue_held:
        return Hears(who, UNKNOWN, _HELD, [])
    if how == STEP and who in world.queue_held and who not in world.moving:
        why = _HELD
    if how:
        return Hears(who, how, why, [])
    if why == CANCELLED and world.began.get(who) == 0 and world.states.get(who, world.rested.get(who)) == "cancelled":
        return Hears(who, UNKNOWN, "Its first turn was cancelled before it began", [])
    return Hears(who, UNKNOWN, _SHUT[why], [])


_SHUT: Final = {
    SETTLED: "It isn't among the open threads of its machine",
    CANCELLED: "Its last turn was stopped by hand, and it reads this once somebody lets it go on",
    DONE: "It has done its task, and a message would start a new one",
}


def shut(world: World, x: Address) -> str:
    how, why = _stands(world, _now(world, x))
    return "" if how else _SHUT[why]


def takes_work(world: World, x: Address) -> bool:
    who = _now(world, x)
    return who not in world.moving and who not in world.queue_held and reach(world, who).how in (STEP, WAKE, LATER)


def rings(world: World, found: Hears, kind: str, x: Address, age: float, waited: float | None = None) -> bool:
    if kind not in RINGS or found.how in (STEP, LATER) or age >= OLD_S:
        return False
    by = found.whom if found.how == WAKE and found.whom else _now(world, x)
    if found.how == OWNER:
        due = age >= found.after
    else:
        due = (age if waited is None else waited) >= HOUR_S
    return due and by[0] == world.here


def _receipt(world: World, news: Line | Ask, whom: Address) -> bool:
    known, who = _known(world), _now(world, whom)
    return any(world.mark(desk.read_by(news, one)).seen >= news.at for one in (who, *known.olds.get(who, ())))


def has_read(world: World, news: Line | Ask, whom: Address) -> bool:
    if whom == news.lead == NOBODY and news.original:
        return isinstance(news, Line) and not news.ready and _receipt(world, news, news.original)
    if _receipt(world, news, whom):
        return True
    name = news.key if isinstance(news, Line) else news.id
    anybody = _known(world).read.get(name, 0) < news.at <= world.mark(name).seen
    return anybody and same(world, news.original or news.lead, whom)


def fresh(world: World, *, also: Collection[str] = (), since: float | None = None, prompt: str = "") -> bool:
    here, now = world.here, time.time()
    if prompt:
        roles = {who for who, (title, _) in world.titles.items() if title.casefold().startswith("captain · ")}
        roles.update(world.moves)
        roles.update(world.moves.values())
        roles.update(lead for _, _, lead in world.heirs)
        roles.update(word.lead for word in world.words)
        roles.update(world.led.values())
        roles.update(one.original or one.lead for one in (*world.lines, *world.asks))
        roles.update(to for _, _, to in world.past)
        also = {prompt, *also, *(name for machine, name in roles if machine == here and name)}
        look = threads.look(now, prompt=prompt, also=also)
    else:
        look = threads.look(now)
    if look is None or look.trouble or look.machine != here:
        world.machines[here] = look.trouble if look and look.trouble else "it has no T3"
        world.fresh = False
        return False
    try:
        held = {(here, id_) for id_ in waiting.held()}
    except OSError, sqlite3.Error, HarnessError:
        world.machines[here] = "T3's queue cannot be read right now"
        world.fresh = False
        return False
    last = world.listed.get(here, 0)
    recent = (world.alive,) if prompt else (_known(world).came, world.alive)
    lately = [who for table in recent for who, at in table.items() if at > last]
    known = {who[1] for who in lately if who[0] == here}
    if not prompt:
        known.update(who[1] for who in (*world.states, *world.rested) if who[0] == here)
    open_ = {one.id for one in look.threads}
    gone = {(here, old): to for old, (to, _) in look.moved.items()}
    moves = world.moves | gone
    targets = (threads.follow(moves, (here, name)) for name in known.union(also))
    try:
        rested = threads.put_to_rest({name for machine, name in targets if machine == here} - open_, since)
    except OSError, sqlite3.Error, HarnessError:
        world.machines[here] = threads.REST_UNKNOWN
        world.fresh = False
        return False

    for table in (
        world.states,
        world.projects,
        world.last,
        world.began,
        world.asked,
        world.titles,
        world.rested,
    ):
        for who in [who for who in table if who[0] == here]:
            del table[who]
    world.children = {who for who in world.children if who[0] != here}
    world.done = {who for who in world.done if who[0] != here}
    world.queue_held = {who for who in world.queue_held if who[0] != here} | held
    world.moving = {who for who in world.moving if who[0] != here}
    by_root = {one.folder or one.root: repos for one in look.threads if (one.folder or one.root) and (repos := world.repos.get((here, one.id)))}
    for one in (*look.threads, *rested):
        who = here, one.id
        if one.parent or getattr(one, "helper", False) or one.id.startswith("thread:subagent:"):
            world.children.add(who)
        if not world.repos.get(who) and (folder := one.folder or one.root) in by_root:
            world.repos[who] = by_root[folder]
        if one.id in open_:
            world.states[who], world.projects[who] = one.state, one.project
        else:
            world.rested[who] = one.state
            world.origins[who] = (
                one.project,
                world.repos.get(who) or world.origins.get(who, ("", ()))[1],
            )
        world.began[who], world.titles[who] = one.began, (one.title, one.last)
        if one.asked:
            world.asked[who] = one.asked
        if one.moving:
            world.moving.add(who)
        if one.finished:
            world.done.add(who)
        else:
            world.last[who] = one.last
    world.moves = moves
    world.moved = {**gone, **world.moved}
    world.left |= {(here, old): when for old, when in look.left.items()}
    world.machines[here], world.listed[here] = "", now
    world.known, world.fresh = None, True
    bring(world)
    return True


OURS: Final = "From the harness, not from your user."


def claim(state: Path, who: str, way: str, keys: Collection[str], now: float, *, at_step: bool = False) -> list[str]:
    with desk.writing(state, desk.HOOK_S if at_step else 5, reads=at_step) as db:
        ask = "SELECT what FROM desk_told WHERE thread = ?"
        told = {row[0] for row in db.execute(ask, (who,))}
        if not (new := [key for key in keys if f"{way}:{key}" not in told]):
            return []
        mine = db.execute(
            """INSERT INTO desk_told(thread, what, at) VALUES(?1, ?2, ?3) ON CONFLICT(thread, what) DO UPDATE SET at = ?3
               WHERE abs(?3 - at) >= ?4""",
            (who, f"tried:{way}", now, AGAIN_S),
        )
        if not mine.rowcount:
            return []
        if at_step:
            desk.told(db, who, [f"{way}:{key}" for key in new], now, f"tried:{way}", new)
        return new


def claimed(state: Path, who: str, way: str, keys: Collection[str], now: float) -> None:
    desk.tell(state, who, [f"{way}:{key}" for key in keys], now, over=f"tried:{way}")


def _woke(key: str, whom: Address) -> str:
    return f"{desk.key('woke', key)}.{desk.key(*whom)[: desk.SHORT]}"


def _new(state: Path, world: World, whom: Address, keys: Collection[str]) -> list[str]:
    with migration_view.opened(desk.store(state)) as db:
        ask = "SELECT substr(what, 6) FROM desk_told WHERE thread = ? AND what GLOB 'woke:*'"
        told = {row[0] for row in db.execute(ask, (whom[1],))} if db else set[str]()
    olds = _known(world).olds.get(whom, ())
    return [key for key in keys if key not in told and not any(world.mark(_woke(key, x)).seen for x in olds)]


def selections(names: Collection[str], *, required: str = "", auto_settled: bool = False, completed: bool = False) -> dict[str, Row] | None:
    from harness_core import goes_on

    try:
        current = goes_on.required()
        if required and current != required:
            return {}
        if not current:
            return None
        picked = goes_on.selections(names, auto_settled=auto_settled, completed=completed)
        return {thread: model for thread, model in picked.items() if model.get("instanceId") == current}
    except goes_on.ODD:
        return {}


def send(
    thread: str,
    what: str,
    text: str,
    models: dict[str, Row] | None,
    seconds: float,
    *,
    anew: str = "",
    auto_settled: bool = False,
    completed: bool = False,
) -> None:
    from harness_core import goes_on, move_t3

    if models is None and not goes_on.required():
        message, flags = (f"{text}\n\n{anew}", ("--fresh",)) if anew else (text, ())
        move_t3.check_return(thread, auto_settled=auto_settled)
        move_t3.t3("thread", "send", *flags, thread, "-", text=message, seconds=seconds)
        return
    if not models or not (model := models.get(thread)):
        raise move_t3.Deferred("Waiting for the required provider on this thread")
    try:
        move_t3.says(
            thread,
            f"harness:notice:{desk.key(thread, what)}",
            text,
            model,
            anew,
            required=model["instanceId"],
            auto_settled=auto_settled,
            completed=completed,
            exact=True,
        )
    except move_t3.Lost:
        raise move_t3.Changed("T3 did not confirm the message") from None


def wake(
    state: Path,
    world: World,
    whom: Address,
    lines: Mapping[str, str],
    now: float,
    head: str = OURS,
    *,
    anew: Callable[[], str] | None = None,
    returning: bool = False,
    check_reply: bool = False,
    models: dict[str, Row] | None = None,
) -> bool | None:
    if whom[0] != world.here or not lines:
        return False
    if not (new := _new(state, world, whom, lines)):
        return True
    more = anew() if anew else ""
    if not fresh(world) or _stands(world, whom, returning=returning)[0] != WAKE:
        return False
    from harness_core import move_t3, move_there

    rested, completed = whom in world.rested, world.states.get(whom) != "new"
    if models is None:
        models = selections([whom[1]], auto_settled=rested, completed=completed)
    if models is not None and whom[1] not in models:
        neighbours.wakes_at(state, now + AGAIN_S)
        return False
    if not (new := claim(state, whom[1], "woke", new, now)):
        return False
    asks = True
    with suppress(move_there.No):
        asks = move_there.asks(whom[1])
    if asks:
        return False
    text = "\n".join([head, *dict.fromkeys(lines[key] for key in new)])
    try:
        send(whom[1], "wake:" + "\n".join(sorted(new)), text, models, ANSWER_S, anew=more, auto_settled=rested, completed=completed)
    except move_t3.Deferred, move_t3.Refused:
        with desk.writing(state) as db:
            db.execute("DELETE FROM desk_told WHERE thread = ? AND what = 'tried:woke' AND at = ?", (whom[1], now))
        neighbours.wakes_at(state, now + AGAIN_S)
        return False
    except move_t3.Busy:
        return False
    except move_t3.Changed:
        if not check_reply:
            return False
        from harness_core import kept_messages

        came = kept_messages.direct(world.here, whom[1], now - desk.NEAR_S)
        if more:
            text = f"{text}\n\n{more}"
        if not any(message == text for _, message, _ in came):
            return None
    claimed(state, whom[1], "woke", new, now)
    desk.note(state, [_woke(key, whom) for key in new], now)
    desk.spread(state, now)
    return True


def woken(state: Path, whom: Address) -> float:
    with migration_view.opened(desk.store(state)) as db:
        ask = "SELECT max(at) FROM desk_told WHERE thread = ? AND what GLOB 'woke:*'"
        return (db.execute(ask, (whom[1],)).fetchone()[0] or 0.0) if db else 0.0


def leads_part(state: Path, about: str, *, world: World | None = None) -> Address | None:
    if not (here := world.here if world else threads.machine()):
        return None
    world = world or desk.world(state, here)
    return _whole(world, belongs(world, (), about), None, 0).whom


def matter(
    state: Path,
    part: str,
    unit: str,
    why: str,
    *,
    about: str = "",
    kind: str = desk.STUCK,
    folder: Path | None = None,
    to: Address | None = None,
    quiet: bool = False,
) -> bool:
    if not (here := threads.machine()):
        return False
    now, mine = time.time(), (here, part)
    world = desk.world(state, here)
    old = [one for one in world.asks if one.sender == mine and not one.over]
    if not why and not old:
        return True
    repos = desk.works_in(folder) if why and folder and folder != Path.home() else ()
    to = to or belongs(world, repos, about)
    if len(old) == 1 and (old[0].text, old[0].lead) == (why, to):
        return True
    same = bool(why) and quiet and [one.lead for one in old] == [to]
    with desk.writing(state) as db:
        if same:
            db.execute("UPDATE desk_asks SET text = ? WHERE id = ?", (why, old[0].id))
        else:
            db.executemany("UPDATE desk_asks SET over = ? WHERE id = ?", [(now, one.id) for one in old])
    if why and not same:
        desk.say(state, mine, to, unit, now, asks={kind: (why, "")})
    desk.spread(state, now)
    return True
