"""Who hears of a thread now, and how.

Something has happened to a thread, or it has said something. Whoever leads it may have moved to another machine since, have
handed over their desk, be settled, be stopped by hand, wait for a person, or be the thread itself. Whoever has news asks here
instead of working it out, so there is one answer. `docs/desk.md` has it as a table, and each row of that is a test.

A move is the same person at another address. A take-over is another person: what the one before has read is new to them. If
nobody has given a thread its work, that is the owner. If it isn't known who did, that is not the same: then whoever leads the
project hears it. Who that is, somebody has said once (`desk.leads`). It is never worked out from what lies on desks.

All of it goes by what was read already, so a hook can ask for many threads at once. Only `fresh`, `wake` and `woken` look at
T3 or into the store."""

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
from harness_core.threads import Address

STEP: Final = "step"
"""They work, and read it between two steps. If they wait for a person, after the answer: T3 would take a message for it."""
WAKE: Final = "wake"
"""They rest. A message starts a turn, and only their own machine sends it."""
LATER: Final = "later"
"""Their own last turn has ended with an error. That is news of its own, for whoever leads them. If they don't go on within an
hour, those hear this too."""
OWNER: Final = "owner"
UNKNOWN: Final = "unknown"
"""Nobody can say right now how they are. It is asked again, and never left at that."""

SETTLED: Final = "settled"
DONE: Final = "done"
CANCELLED: Final = "cancelled"
FAILED: Final = "failed"
HELD: Final = "held"
_HELD: Final = "T3 holds back what comes for it, so a message cannot wake it"
ITSELF: Final = "itself"
ROOM_S: Final = 120
"""The list of another machine that is so little younger than a move may not have the thread yet."""
HOUR_S: Final = 3600
"""So long somebody can be deaf, or a machine silent, before somebody else hears of it."""
OLD_S: Final = 86_400
"""Nobody's phone rings for what is older. It lies on the desk all the same."""
RINGS: Final = frozenset((*desk.KINDS, desk.STOPPED))
"""What the owner's phone is for. That an account is full is said by whoever looks after the accounts, and that a thread is
done can be seen in T3."""
AGAIN_S: Final = 600
"""After so long it is tried again to tell somebody who could not be told."""
ANSWER_S: Final = 15


class Hears(NamedTuple):
    whom: Address | None
    """Nobody, if it is the owner."""
    how: str
    why: str
    """For whoever hears it, or for whoever asks why it isn't somebody else."""
    passed: list[tuple[Address, str]]
    """Who would have heard it before, and why they don't."""
    after: float = 0
    """So long after the news the owner hears it at the earliest."""


@dataclass
class _Known:
    """What every question needs, put together once. A person goes by the address that they have now."""

    heirs: dict[Address, tuple[float, Address]] = field(
        default_factory=dict[Address, tuple[float, Address]]
    )
    """Who leads in the place of whom, and since when."""
    olds: dict[Address, list[Address]] = field(
        default_factory=lambda: defaultdict[Address, list[Address]](list)
    )
    """Under which addresses somebody was there before."""
    words: dict[Address, tuple[float, Address, list[Address]]] = field(
        default_factory=dict[Address, tuple[float, Address, list[Address]]]
    )
    """By somebody's word: since when, who, and who had led it before."""
    began: dict[Address, Address] = field(default_factory=dict[Address, Address])
    """Who gave the work, before a subject or an explicit transfer decides who leads it."""
    whole: set[Address] = field(default_factory=set[Address])
    captains: set[Address] = field(default_factory=set[Address])
    awaiting_moves: set[str] = field(default_factory=set[str])
    subjects: dict[Address, str] = field(default_factory=dict[Address, str])
    tickets: dict[tuple[str, str], set[Address]] = field(
        default_factory=lambda: defaultdict(set)
    )
    inferred: set[Address] = field(default_factory=set[Address])
    unassigned: set[Address] = field(default_factory=set[Address])
    reports: dict[Address, Address] = field(default_factory=dict[Address, Address])
    """From before assignments were kept by themselves: a report may be the only sign of one."""
    redirected: bool = False
    """A new look can disprove the last report that led a line or a question elsewhere."""
    leads: dict[Address, Address] = field(default_factory=dict[Address, Address])
    inherited: set[tuple[Address, Address]] = field(
        default_factory=set[tuple[Address, Address]]
    )
    """An answer from an inherited desk to the writer makes nobody a new lead."""
    unclear: dict[Address, set[Address]] = field(
        default_factory=lambda: defaultdict(set)
    )
    below: tuple[Address, dict[Address, bool]] = field(
        default_factory=lambda: (NOBODY, {})
    )
    """Kept while one lead writes to many threads below it, with one answer for each thread."""
    hands: dict[tuple[Address, str, str], str] = field(
        default_factory=dict[tuple[Address, str, str], str]
    )
    """By piece too, because a reader can work for several desks."""
    desks: set[Address] = field(default_factory=set[Address])
    """Who leads now, led before or came after. What goes up can reach only one of these."""
    came: dict[Address, float] = field(default_factory=dict[Address, float])
    """When it was first heard that somebody is there. A list from before doesn't say it."""
    read: dict[str, float] = field(default_factory=dict[str, float])
    """The newest state of a line or a question that somebody has read by name."""


def _now(world: World, address: Address) -> Address:
    """The same thread, wherever it is now."""
    return threads.follow(world.moves, address)


def _known(world: World) -> _Known:
    """Who leads whom, by the address that each has now: both sides may have moved, before or after something was said. Whoever
    leads again is nobody's predecessor any more, and above whoever leads a whole project is only who gave them that. First
    comes who began what, which still counts after a move and after a lead hands over, then who was named since. Reports come
    last: a lead may have written to somebody who has just been given to them, and an old machine goes on reporting to the
    former one. A former lead is never taken from the copy of a line that the new one has got."""
    if world.known is not None:
        return cast(_Known, world.known)
    found = _Known()

    def there(who: Address, when: float) -> None:
        """Only this address counts, and the first time. A line that somebody writes now makes nobody new."""
        if when:
            found.came[who] = min(found.came.get(who, when), when)

    for old, new in world.moves.items():
        there(new, world.left.get(old, 0))
        if (now := _now(world, old)) != old:
            found.olds[now].append(old)
    for when, old, new in sorted(world.heirs):
        there(new, when)
        old, new = _now(world, old), _now(world, new)
        if old != new:
            found.heirs.pop(new, None)
            found.heirs[old] = when, new
    whole = {
        _heir(found.heirs, old, None) for old in found.heirs if desk.is_project(old)
    }
    found.leads |= dict.fromkeys(whole, NOBODY)
    for old, lead in world.led.items():
        now = _now(world, old)
        if found.leads.get(now, NOBODY) == NOBODY:
            found.leads[now] = lead
        there(lead, world.noted.get(old, 0))
    found.began = {**found.leads}
    found.whole = whole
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
    found.desks.update(whose(world, lead) for lead in found.leads.values())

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
        if (now not in found.words or when <= found.words[now][0]) and names(
            world, sender, to
        ):
            found.reports[now] = to
            if now not in found.words:
                assigned(now, to)
        there(to, when)
    for ask in sorted(world.asks, key=lambda one: -one.when):
        if ask.kind not in desk.KINDS:
            continue
        to = ask.original or ask.lead
        now = _now(world, ask.sender)
        if (
            not ask.route
            and ask.kind == desk.WORD
            and now not in found.leads
            and names(world, ask.sender, to)
        ):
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
    found.desks.update(_now(world, lead) for lead in found.leads.values())
    found.desks.update(_now(world, lead) for lead in world.led.values())
    for one in (*world.lines, *world.asks):
        original = one.original or one.lead
        found.desks.add(_now(world, original))
        if one.lead != original:
            found.redirected = True
    found.desks.update(_now(world, new) for _, _, new in world.heirs)
    found.desks.update(_now(world, x.lead) for x in world.words)
    return found


def _listed(world: World, who: Address) -> bool:
    return (
        (who in world.states or who in world.done)
        and who not in world.moves
        and whose(world, who) == who
    )


def _listed_at(world: World, who: Address) -> float:
    machine = who[0]
    if (
        world.trouble
        or machine in world.unread
        or machine in world.lost
        or world.machines.get(machine, "unknown")
    ):
        return 0
    listed = world.listed.get(machine, 0)
    if not (machine == world.here and world.fresh):
        listed = min(listed, world.told.get(machine, ("", listed))[1])
    return listed


def _current(world: World, who: Address) -> bool:
    return (
        (listed := _listed_at(world, who)) > 0
        and -ROOM_S <= world.at - listed <= neighbours.SILENT_S
        and _listed(world, who)
        and who not in world.done
        and who not in world.moving
    )


def _awaiting_moves(world: World, known: _Known) -> set[str]:
    repos: set[str] = set()
    leads_without_repos: set[Address] = set()
    for who, old in known.olds.items():
        if (
            who in world.states
            or who in world.rested
            or who in world.done
            or who in known.heirs
        ):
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
        if places := _place(world, who)[1]:
            repos.update(
                repo for repo in places if whose(world, (desk.PART, repo)) == lead
            )
        else:
            leads_without_repos.add(lead)
    if leads_without_repos:
        repos.update(
            part[1]
            for part in known.heirs
            if desk.is_project(part) and whose(world, part) in leads_without_repos
        )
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
    """An assigned ticket and a ticket heading are evidence. A mention in prose or an inherited ticket is not."""
    shift, data = world.tickets.get(who[0], (0.0, {}))
    row = data.get("threads", {}).get(who[1])
    keys: set[str] = set()
    if row and not row.get("helps") and 0 < row.get("since", 0) + shift <= world.at:
        keys.add(row["ticket"])
    if match := threads.TICKET.match(title):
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
        if (
            head.casefold() != "captain"
            or who in known.whole
            or not _listed(world, who)
        ):
            continue
        lead = leads(world, who)
        if not lead or lead not in known.whole:
            continue
        repos = _place(world, who)[1]
        subject, _ = _trailing_tickets(rest.partition(" · ")[0].strip())
        if not subject or subject.endswith("…") or not repos:
            continue
        if any(whose(world, (desk.PART, repo)) != lead for repo in repos):
            continue
        if (
            who not in known.words
            and whose(world, known.began.get(who, NOBODY)) != lead
        ):
            continue
        projects.add(lead)
        captains.add(who)
        for repo in repos:
            names[repo, subject.casefold()].add(who)
        if (
            _current(world, lead)
            and _current(world, who)
            and who not in world.queue_held
            and reach(world, who).how in (STEP, WAKE)
        ):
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
        if who in known.whole or not _listed(world, who):
            continue
        lead = leads(world, who)
        if not lead or (lead not in projects and lead not in captains):
            continue
        if (
            who not in known.words
            and whose(world, known.began.get(who, NOBODY)) != lead
        ):
            continue
        if who not in captains and (
            who in world.done
            or title.casefold().startswith("captain · ")
            or who[1].startswith(readings.OURS)
            or goes_on.reads(title)
        ):
            continue
        repos = _place(world, who)[1]
        keys = _tickets(world, who, title)
        captain = who if who in captains else lead
        if captain in captains:
            certain = who == captain or (len(keys) == 1 and _current(world, who))
            for repo in set(repos).intersection(_place(world, captain)[1]):
                for ticket in keys:
                    if certain:
                        known.tickets[repo, ticket].add(captain)
                    else:
                        uncertain.add((repo, ticket, captain))
        elif (
            who not in known.words and who not in known.reports and _current(world, who)
        ):
            pending[who] = lead, repos, title, keys
    for repo, ticket, captain in uncertain:
        owners = known.tickets[repo, ticket]
        if captain not in owners:
            owners.add(NOBODY)
    for who, (lead, repos, title, keys) in pending.items():
        if not known.awaiting_moves.isdisjoint(repos):
            known.unassigned.add(who)
            continue
        head, _, rest = title.partition(" · ")
        tagged = head.casefold() == "writer"
        subject, _ = _trailing_tickets(rest.partition(" · ")[0] if tagged else head)
        matched = {
            owner
            for repo in repos
            for owner in names.get((repo, subject.casefold()), ())
        }
        if not tagged and not matched and len(keys) == 1:
            if owner := for_ticket(world, lead, repos, next(iter(keys))):
                matched.add(owner)
        if len(matched) != 1 or any(
            whose(world, (desk.PART, repo)) != lead for repo in repos
        ):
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


def subjects(
    world: World, lead: Address, repos: Collection[str] = ()
) -> dict[Address, str]:
    """Current subject captains of this declared project desk, using only the desk snapshot."""
    lead = _now(world, lead)
    project = set(repos or _place(world, lead)[1])
    if not project or any(whose(world, (desk.PART, repo)) != lead for repo in project):
        return {}
    return {
        who: subject
        for who, subject in _known(world).subjects.items()
        if leads(world, who) == lead and not project.isdisjoint(_place(world, who)[1])
    }


def for_ticket(
    world: World, lead: Address, repos: Collection[str], ticket: str
) -> Address | None:
    """A ticket shared across subjects cannot choose between them."""
    known = _known(world)
    if not known.awaiting_moves.isdisjoint(repos):
        return None
    owners = {who for repo in repos for who in known.tickets.get((repo, ticket), ())}
    if len(owners) != 1 or any(
        whose(world, (desk.PART, repo)) != lead for repo in repos
    ):
        return None
    owner = next(iter(owners))
    return owner if owner in known.subjects and leads(world, owner) == lead else None


def subject_captain(world: World, writer: Address) -> Address | None:
    """The confirmed subject desk, including direct launches and explicit transfers."""
    lead = leads(world, writer)
    if lead in _known(world).subjects and not set(
        _place(world, _now(world, writer))[1]
    ).isdisjoint(_place(world, lead)[1]):
        return lead
    return None


def captain_hold(world: World, sender: Address, to: Address) -> bool:
    known = _known(world)
    captain, writer = whose(world, sender), whose(world, to)
    if captain not in known.captains or to == NOBODY or to[0] == desk.PART:
        return False
    if writer in known.whole:
        return False
    return above(world, captain, writer) or (
        writer not in world.states and not_known(world, writer)
    )


def started_by(world: World, writer: Address) -> Address | None:
    return _known(world).began.get(_now(world, writer))


def missing_subject(world: World, writer: Address) -> bool:
    return _now(world, writer) in _known(world).unassigned


def new_subject(world: World, writer: Address) -> bool:
    """The first ordinary message can record this assignment with the message itself."""
    return _now(world, writer) in _known(world).inferred


def by_name(world: World, x: Address) -> Address | None:
    """The named lead, including reports from before the upgrade, after moves and hand-overs."""
    known, now = _known(world), _now(world, x)
    word = known.words.get(now)
    named = word[1] if word else known.reports.get(now)
    return whose(world, named) if named else None


def _place(world: World, address: Address) -> tuple[str, Collection[str]]:
    """Use the address at the time of the report. A move is the same actor. A desk successor is not. A title on one side of a
    move doesn't overrule a repository that is known on the other."""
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


def _succeeds(world: World, to: Address, old: Address) -> bool:
    """The intended recipient is a proven lead or one of its successors. A different desk may end there too."""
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
    if (word := known.words.get(writer)) and any(
        _succeeds(world, recipient, old) for old in (word[1], *word[2])
    ):
        return True
    return _shared(world, sender, to)


def above(world: World, lead: Address, writer: Address) -> bool:
    """Whether this desk holds the writer's work directly or through another lead."""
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
    """Whether this one decides about the pieces of `who`: as a lead above them, or because they lead the whole project. Of a closed thread
    that no list knows any more its hand-ins say which project that is. They never say who hears of something."""
    if above(world, lead, who):
        return True
    repos = _place(world, who)[1] or world.handed_in.get(world.now(who), ())
    return bool(repos) and whose(world, belongs(world, repos)) == whose(world, lead)


def uncertain(world: World, mine: Address, to: Address | None) -> bool:
    """What an older message cannot establish. A later reply must not reverse a possible relationship. A single line can't unset
    a lead who was named."""
    known = _known(world)
    if not to:
        writer = _now(world, mine)
        return writer not in known.words and bool(known.unclear.get(writer))
    return (
        whose(world, mine) in known.unclear.get(_now(world, to), ())
        or _matches(world, mine, to) is None
    )


def names(world: World, mine: Address, to: Address) -> bool:
    """Whether a report can name a lead. Check the original recipient's project before following the desk."""
    known, writer, recipient = _known(world), _now(world, mine), _now(world, to)
    if writer in known.whole or recipient == NOBODY or recipient[0] == desk.PART:
        return False
    holder, target = whose(world, mine), whose(world, to)
    if (
        holder == target
        or (holder, recipient) in known.inherited
        or holder in known.unclear.get(recipient, ())
    ):
        return False
    if whose(world, known.began.get(recipient, NOBODY)) == holder:
        return False
    if above(world, mine, recipient) or (
        target != recipient and above(world, mine, target)
    ):
        return False
    return _matches(world, mine, to) is True


def answers(world: World, mine: Address, to: Address) -> bool:
    from harness_core.leading import reads

    known = _known(world)
    starter, other = (known.began.get(_now(world, x), NOBODY) for x in (mine, to))
    if starter == NOBODY or not same(world, starter, other):
        return False
    sender, recipient = whose(world, mine), whose(world, to)
    if recipient in known.subjects and sender not in known.subjects:
        return False
    lead = {whose(world, by) for x, by in known.leads.items() if not reads(x, world.titles.get(x, ("",))[0])}  # fmt: skip
    return lead.isdisjoint((sender, recipient))


def default_lead(world: World, mine: Address, last: Address | None, began: Address | None) -> Address | None:  # fmt: skip
    """Use the same decision even for a thread not yet registered in the shared list."""
    if began and mine not in world.led:
        world.led[mine], world.known = began, None
        bring(world)
    if last and not by_name(world, mine) and names(world, mine, last):
        return whose(world, last)
    return _above(world, _now(world, mine), None)


def brought(world: World, x: Address, lead: Address, when: float, asks: bool = False, *, route: str = "", unit: str = "", tip: str = "") -> Address:  # fmt: skip
    """Deliver work by assignment, never by a report or refresh time. Only an old message needs inference. An older `--to` may
    be proven only by the next list of its machine, and a routine line from that gap is no newer decision."""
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
        return lead
    _, to, olds = word
    if route == desk.FOLLOW or lead == NOBODY:
        return to
    if any(_succeeds(world, _now(world, lead), old) for old in olds):
        return to
    return to if not asks and names(world, x, lead) else lead


def bring(world: World) -> None:
    """Recompute the delivery view after a move or a fresh look. Keep the written addresses as evidence."""
    if not world.words:
        known = _known(world)
        if not known.words and not known.reports and not known.redirected:
            return

    @cache
    def goes(sender: Address, lead: Address, asks: bool, route: str) -> Address:
        """The same for all that one thread has written to one lead."""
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
    """Rule out unrelated threads before routing each line or finished turn. Only full routing can say yes."""
    return _now(world, mine) in _known(world).desks


def whose(world: World, x: Address, at: float | None = None) -> Address:
    """Where a thread is now, or who leads in its place.

    `at` is when something was begun or handed out, never when there was news of it. What was there before a hand-over goes to
    whoever took over, and what the one before begins afterwards stays with them. Without a time it always goes to whoever
    leads now. That is right for all that a thread says."""
    return _heir(_known(world).heirs, _now(world, x), at)


def _heir(heirs: Mapping[Address, tuple[float, Address]], now: Address, at: float | None) -> Address:  # fmt: skip
    """Whoever has taken over, for what was said until then. A project had no lead of its own before somebody said it, so there
    the time doesn't matter."""
    first, seen = now, {now}
    while (then := heirs.get(now)) and (at is None or now[0] == desk.PART or at <= then[0]):  # fmt: skip
        if then[1] in seen:
            return first
        seen.add(now := then[1])
    return now


def same(world: World, a: Address, b: Address) -> bool:
    """One thread before and after a move. Whoever has taken over is somebody else."""
    return _now(world, a) == _now(world, b)


def before(world: World, me: Address) -> list[Address]:
    """In whose place this thread leads now, with all the addresses that they ever had."""
    known, mine = _known(world), _now(world, me)
    theirs = [old for old in known.heirs if whose(world, old) == mine != old]
    return [one for old in theirs for one in (old, *known.olds.get(old, ()))]


def _above(world: World, who: Address, at: float | None) -> Address | None:
    """Whoever leads this one now. `NOBODY` if that is the owner, and None if it isn't known. If somebody has taken over from
    their own lead, it is whoever led that one. `at` belongs to the first of them. Whoever leads that one leads it now."""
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
    """Whoever leads this thread now. None, if that is the owner or isn't known."""
    lead = _above(world, _now(world, x), at)
    return lead if lead != NOBODY else None


def not_known(world: World, x: Address) -> bool:
    """Whether nobody can say who gave this thread its work. That is not the same as nobody."""
    return _above(world, _now(world, x), None) is None


def _stands(world: World, who: Address, *, returning: bool = False) -> tuple[str, str]:
    """How somebody hears of something now, and why. If they don't at all, only the reason why not. Whoever settles a thread
    takes it out, but T3 does that by itself as well, in the middle of the work. A child that has completed can go on with what
    it began, and one that failed or was cancelled can't. A queue that is held after an error clears once the account is back,
    so that is no stop by hand."""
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
        return LATER, "Its own last turn ended with an error, so it hears this once it goes on"  # fmt: skip
    return UNKNOWN, f"This harness doesn't know what `{threads.one_line(state, 40)}` means"  # fmt: skip


def belongs(world: World, repos: Collection[str], about: str = "") -> Address:
    """On whose desk something lies that belongs to nobody's piece: that of the project with these repositories, or else of this part of
    the harness, or else of the harness. Who leads it is asked when somebody reads it, so it moves along."""
    its = [(desk.PART, repo) for repo in sorted(repos)]
    said = _known(world).heirs
    if led := [one for one in its if one in said]:
        return max(led, key=lambda one: said[one][0])
    return (desk.PART, about) if about else its[0] if its else desk.HARNESS


def _how(world: World, who: Address, me: Address | None, waited: float) -> tuple[str, str]:  # fmt: skip
    how, why = ("", ITSELF) if who == me else _stands(world, who)
    if how == LATER and min(waited, world.at - world.last.get(who, 0)) >= HOUR_S:
        return "", HELD if why == _HELD else FAILED
    return how, why


def _unled(world: World, one: Address, me: Address | None = None, waited: float = 0) -> str:  # fmt: skip
    """Why whoever leads the harness hears this, and not whoever leads the project that it is about. Empty if those do."""
    who = whose(world, one)
    if one == desk.HARNESS or who == one and one[1] in desk.PARTS:
        return ""
    if who == one:
        return f"nobody has said who leads {called(world, one)}"
    how, why = _how(world, who, me, waited)
    return "" if how else f"whoever leads {called(world, one)} {desk.GONE.get(why, 'is that thread itself')}"  # fmt: skip


def called(world: World, one: Address) -> str:
    """What people call this project, or this part of the harness. The same on every machine, though a project can have several
    names in T3."""
    if one[1] in desk.PARTS:
        return f"our {one[1]}"
    names = Counter(world.projects[who] for who, its in world.repos.items() if one[1] in its and world.projects.get(who))  # fmt: skip
    return max(sorted(names), key=names.__getitem__, default="") or f"the project with the first commit {one[1][:8]}"  # fmt: skip


def _whole(world: World, one: Address, me: Address | None, waited: float) -> Hears:
    """Whoever leads this project or part, or else whoever leads the harness, or else the owner."""
    passed: list[tuple[Address, str]] = []
    for there in dict.fromkeys((one, desk.HARNESS)):
        if (who := whose(world, there)) == there:
            continue
        how, why = _how(world, who, me, waited)
        if how:
            return Hears(who, how, why, passed)
        passed.append((who, why))
    return Hears(None, OWNER, "Nobody else can hear it", passed, _patience(passed))


def _patience(passed: Collection[tuple[Address, str]]) -> float:
    """How long the owner has for it if they have stopped somebody on the way themselves."""
    return HOUR_S if any(why == CANCELLED for _, why in passed) else 0


def instead(world: World, one: Line | Ask) -> str:
    """What whoever leads the harness has to know if they read something that is for whoever leads a project."""
    if one.lead[0] != desk.PART or not (why := _unled(world, one.lead, waited=world.at - one.when)):  # fmt: skip
        return ""
    return f"This comes to you because {why}. Whoever does says it once, in their own thread: `{desk.LEADS}`"  # fmt: skip


def says(world: World, mine: Address) -> str:
    """Who leads the project in which this thread works, for `harness desk`. Empty if it works in no repository."""
    if not (repos := world.repos.get(mine)):
        return ""
    one = belongs(world, repos)
    who, name = whose(world, one), called(world, one)
    if who == one:
        return f"Nobody has said who leads all of {name}. Whoever does says it once, in their own thread: `{desk.LEADS}`."  # fmt: skip
    if who == mine:
        return f"You lead all of {name}."
    title = threads.one_line(world.titles.get(who, ("",))[0] or who[1], 80)
    return f'"{title}" leads all of {name}{", but " + why if (why := _unled(world, one)) else ""}.'


def all_led(world: World) -> list[str]:
    """Who leads which project, for a person. That nobody has said it for the harness comes first, because its warnings wait for that."""
    said = {one: whose(world, one) for one in _known(world).heirs if desk.is_project(one)}  # fmt: skip
    out = {f'{called(world, one)}: "{threads.one_line(world.titles.get(who, ("",))[0] or who[1], 80)}"' for one, who in said.items()}  # fmt: skip
    nobody = [] if desk.HARNESS in said else [f"Nobody has said who leads the harness, so nobody reads its warnings. Whoever does says it in their own thread: `{desk.LEADS}`."]  # fmt: skip
    return [*nobody, *([f"Who leads what: {'; '.join(sorted(out))}."] if out else [])]


def unsaid(world: World, mine: Address) -> bool:
    """Whether nobody has said yet who leads the project in which this thread works."""
    return (
        bool(repos := world.repos.get(mine))
        and whose(world, one := belongs(world, repos)) == one
    )


def another_leads(world: World, mine: Address) -> bool:
    """Whether somebody else on this machine has said that they lead the whole project in which this thread works, and can hear of it."""
    repos = world.repos.get(mine)
    who = whose(world, belongs(world, repos)) if repos else mine
    return who != mine and who[0] == world.here and bool(_stands(world, who)[0])


_NOT_KNOWN: Final = "Nobody knows who gave it its work"
YOU_LEAD: Final = "you lead there"


def _up(world: World, who: Address | None, me: Address | None, waited: float) -> Hears:  # fmt: skip
    """The way up from here to the first one who can hear it. Above whoever leads all of it is only the owner."""
    seen, passed = set[Address](), list[tuple[Address, str]]()
    while who != NOBODY:
        if who is None:
            place = me or (passed[-1][0] if passed else None)
            one = belongs(world, world.repos.get(place, ()) if place else ())
            if me and whose(world, one) == me:
                break
            found = _whole(world, one, me, waited)
            there = _unled(world, one, me, waited) or (YOU_LEAD if found.whom else "nobody has said who leads the harness")  # fmt: skip
            return found._replace(why=f"{_NOT_KNOWN}, and {there}. {found.why}", passed=[*passed, *found.passed])  # fmt: skip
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


def hears(world: World, lead: Address, at: float | None = None, x: Address | None = None, waited: float = 0, *, hold: bool = False) -> Hears:  # fmt: skip
    """Who hears of something that belongs to this lead, and how. `x` is the thread that it is about, if there is one: nobody
    hears news of themselves. `waited` is how long nobody has heard it yet. The chain of the assignment comes first. After that
    a former lead is better than leaving the work with nobody."""
    me = _now(world, x) if x else None
    if lead[0] == desk.PART:
        return _whole(world, lead, me, waited)
    who = whose(world, lead, at) if lead != NOBODY else NOBODY
    found = _up(world, who, me, waited)
    if hold and me and found.passed and captain_hold(world, me, lead):
        return Hears(whose(world, me), STEP, ITSELF, [])
    if not found.whom and me and (word := _known(world).words.get(me)) and who == whose(world, word[1]):  # fmt: skip
        seen = {me, who, *(one for one, _ in found.passed)}
        for previous in reversed(word[2]):
            other = whose(world, previous)
            if other != NOBODY and other not in seen:
                seen.add(other)
                before = _up(world, other, me, waited)
                if before.whom:
                    return before._replace(passed=[*found.passed, *before.passed])
    return found


def of(world: World, x: Address, at: float | None = None, waited: float = 0) -> Hears:  # fmt: skip
    """Who hears of this thread, and how."""
    me = _now(world, x)
    lead = _known(world).leads.get(me)
    if lead and lead != NOBODY:
        return hears(world, lead, at, me, waited)
    return _up(world, lead, me, waited)


def also(world: World, giver: Address, x: Address) -> bool:
    """Whether somebody who has given a thread work hears of it beside its lead. Only they themselves: nobody above them has
    asked for it. Not if they are the lead, or hear it in the lead's place."""
    if subject_captain(world, x):
        return False
    who = whose(world, giver)
    return hears(world, giver, x=x).whom == who != of(world, x).whom


def news(world: World, one: Line | Ask) -> Hears:
    """Who hears of what lies on a desk, and how: whom it names, or else whoever leads the thread."""
    waited = world.at - one.when
    if one.lead == NOBODY:
        return of(world, one.sender, waited=waited)
    hold = isinstance(one, Ask) and one.kind == desk.DONT
    return hears(world, one.lead, x=one.sender, waited=waited, hold=hold)


def nobody_yet(world: World, one: Line | Ask) -> bool:
    """Whether a person should see it: no lead hears of it, or it can't wait and a lead could not be reached for an hour."""
    found = news(world, one)
    if not found.whom:
        return True
    late = isinstance(one, Ask) and one.kind in RINGS and world.at - one.when >= HOUR_S
    return late and found.how in (WAKE, UNKNOWN) and not has_read(world, one, found.whom)  # fmt: skip


def return_to(world: World, who: Address, waited: float = 0) -> Address:
    """An end belongs to its sender. Only a known lead can receive it in their place.
    A stale list or an unreadable machine is no evidence that the sender is gone. A settled helper may be gone from the list of
    its project, so each one on the way is asked."""
    who = _now(world, who)
    how, _ = _stands(world, who, returning=True)
    if (not how or how == LATER) and leads(world, who):
        found = of(world, who, waited=waited)
        if found.whom:
            return found.whom
        passed = [who, *(x for x, _ in found.passed)]
        for place in passed:
            if repos := world.repos.get(place):
                return _whole(world, belongs(world, repos), who, waited).whom or who
    return who


def reach(world: World, x: Address, *, returning: bool = False) -> Hears:
    """How a thread itself hears of something. If it can't, that isn't known: T3 settles its own children once they are done,
    so nobody can say of one that is not there what has become of it."""
    who = _now(world, x)
    how, why = _stands(world, who, returning=returning)
    if why == _HELD or why == CANCELLED and who in world.queue_held:
        return Hears(who, UNKNOWN, _HELD, [])
    if how == STEP and who in world.queue_held and who not in world.moving:
        why = _HELD
    if how:
        return Hears(who, how, why, [])
    if why == CANCELLED and world.began.get(who) == 0 and world.states.get(who, world.rested.get(who)) == "cancelled":  # fmt: skip
        return Hears(who, UNKNOWN, "Its first turn was cancelled before it began", [])
    return Hears(who, UNKNOWN, _SHUT[why], [])


_SHUT: Final = {
    SETTLED: "It isn't among the open threads of its machine",
    CANCELLED: "Its last turn was stopped by hand, and it reads this once somebody lets it go on",
    DONE: "It has done its task, and a message would start a new one",
}


def shut(world: World, x: Address) -> str:
    """Why nobody writes to this thread now: somebody has closed or stopped it, or its task is done. In doubt nothing."""
    how, why = _stands(world, _now(world, x))
    return "" if how else _SHUT[why]


def takes_work(world: World, x: Address) -> bool:
    """Whether somebody can give this thread new work now. The one place for it."""
    who = _now(world, x)
    return who not in world.moving and who not in world.queue_held and reach(world, who).how in (STEP, WAKE, LATER)  # fmt: skip


def rings(world: World, found: Hears, kind: str, x: Address, age: float, waited: float | None = None) -> bool:  # fmt: skip
    """Whether this machine tells the owner on their phone now. `age` is how old the news is. `waited` is how long it has been
    tried to wake somebody or to know how they are, if that began later. Only the machine of a lead knows that it can't be
    woken. All else is said by the machine of the thread."""
    if kind not in RINGS or found.how in (STEP, LATER) or age >= OLD_S:
        return False
    by = found.whom if found.how == WAKE and found.whom else _now(world, x)
    if found.how == OWNER:
        due = age >= found.after
    else:
        due = (age if waited is None else waited) >= HOUR_S
    return due and by[0] == world.here


def has_read(world: World, news: Line | Ask, whom: Address) -> bool:
    """Whether this person has read it, also before they moved. An older harness notes only that it was read, and that was by
    whoever it was said to."""
    known, who = _known(world), _now(world, whom)
    if any(
        world.mark(desk.read_by(news, one)).seen >= news.at
        for one in (who, *known.olds.get(who, ()))
    ):
        return True
    name = news.key if isinstance(news, Line) else news.id
    anybody = known.read.get(name, 0) < news.at <= world.mark(name).seen
    return anybody and same(world, news.original or news.lead, whom)


def fresh(world: World, *, also: Collection[str] = (), since: float | None = None) -> bool:  # fmt: skip
    """Ask T3 again before acting. Include named recipients that may already be at rest, even before their first list.
    A lookup by title also needs those put to rest since the shared list's usual cutoff. The queue is read before anything of
    the old picture is replaced, because a failed read must leave no permission to wake. After a move the first look may find a
    thread at rest already, also one that has come back. A thread can start in a known checkout before its own row is there.
    Whoever has taken over still leads."""
    here, now = world.here, time.time()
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
    lately = [who for table in (_known(world).came, world.alive) for who, at in table.items() if at > last]  # fmt: skip
    known = {who[1] for who in (*world.states, *world.rested, *lately) if who[0] == here}  # fmt: skip
    open_ = {one.id for one in look.threads}
    gone = {(here, old): to for old, (to, _) in look.moved.items()}
    moves = world.moves | gone
    targets = (threads.follow(moves, (here, name)) for name in known.union(also))
    try:
        rested = threads.put_to_rest({name for machine, name in targets if machine == here} - open_, since)  # fmt: skip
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
    world.done = {who for who in world.done if who[0] != here}
    world.queue_held = {who for who in world.queue_held if who[0] != here} | held
    world.moving = {who for who in world.moving if who[0] != here}
    by_root = {
        one.folder or one.root: repos
        for one in look.threads
        if (one.folder or one.root) and (repos := world.repos.get((here, one.id)))
    }
    for one in (*look.threads, *rested):
        who = here, one.id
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
"""So begins each message of the harness itself. After it comes what it is about, and no explanation: it lands in the conversation
of somebody who leads."""


def claim(state: Path, who: str, way: str, keys: Collection[str], now: float, *, at_step: bool = False) -> list[str]:  # fmt: skip
    """Those of these keys that this process is to tell somebody now. None, if another one is just doing it or it went wrong a
    moment ago. A step has its text ready. Count it as read in the same write, or a busy store between writes would
    leave a claim for a question nobody heard. Whoever claimed it a moment ago may have read the clock after this one."""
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
            desk.told(
                db, who, [f"{way}:{key}" for key in new], now, f"tried:{way}", new
            )
        return new


def claimed(state: Path, who: str, way: str, keys: Collection[str], now: float) -> None:
    """They have been told. The next thing need not wait for the pause after a failure."""
    desk.tell(state, who, [f"{way}:{key}" for key in keys], now, over=f"tried:{way}")


def _woke(key: str, whom: Address) -> str:
    """The mark that somebody has been woken for this. It goes along when they move."""
    return f"{desk.key('woke', key)}.{desk.key(*whom)[: desk.SHORT]}"


def _new(state: Path, world: World, whom: Address, keys: Collection[str]) -> list[str]:
    """For which of these somebody has not been woken yet, wherever they were then."""
    with migration_view.opened(desk.store(state)) as db:
        ask = "SELECT substr(what, 6) FROM desk_told WHERE thread = ? AND what GLOB 'woke:*'"
        told = {row[0] for row in db.execute(ask, (whom[1],))} if db else set[str]()
    olds = _known(world).olds.get(whom, ())
    return [
        key
        for key in keys
        if key not in told and not any(world.mark(_woke(key, x)).seen for x in olds)
    ]


def wake(state: Path, world: World, whom: Address, lines: Mapping[str, str], now: float, head: str = OURS, *, anew: Callable[[], str] | None = None, returning: bool = False, check_reply: bool = False) -> bool | None:  # fmt: skip
    """Send somebody who rests one message with these lines, each under a key of its own. True if they have all of them.
    With `check_reply`, None means T3 may still record the message. Keep the attempt for the next look.

    Each key goes once to each person, so whoever takes over gets it as well. T3 is asked right before whether they still rest.
    Whether the news still holds is up to whoever has it: ask `fresh` first if it is about a thread of this machine. Only their
    own machine wakes them. If T3 doesn't take it, it is tried again after `AGAIN_S`. Last of all it asks whether a question is
    open there, also an old one: this would be its answer, in the name of a person. T3 may have taken a message although its
    answer got lost, and what has arrived shows that. The other machines are told at once, or one of them would wake a thread
    again that has moved."""
    if whom[0] != world.here or not lines:
        return False
    if not (new := _new(state, world, whom, lines)):
        return True
    more = anew() if anew else ""
    if not fresh(world) or _stands(world, whom, returning=returning)[0] != WAKE:
        return False
    from harness_core import move_t3, move_there

    if not (new := claim(state, whom[1], "woke", new, now)):
        return False
    asks = True
    with suppress(move_there.No):
        asks = move_there.asks(whom[1])
    if asks:
        return False
    text = "\n".join([head, *dict.fromkeys(lines[key] for key in new)])
    try:
        text, flags = (f"{text}\n\n{more}", ("--fresh",)) if more else (text, ())
        move_t3.t3("thread", "send", *flags, whom[1], "-", text=text, seconds=ANSWER_S)
    except move_t3.Busy:
        return False
    except move_t3.Changed:
        if not check_reply:
            return False
        from harness_core import kept_messages

        came = kept_messages.direct(world.here, whom[1], now - desk.NEAR_S)
        if not any(message == text for _, message, _ in came):
            return None
    claimed(state, whom[1], "woke", new, now)
    desk.note(state, [_woke(key, whom) for key in new], now)
    desk.spread(state, now)
    return True


def woken(state: Path, whom: Address) -> float:
    """When this one was woken last, for whatever it was. 0 if never."""
    with migration_view.opened(desk.store(state)) as db:
        ask = "SELECT max(at) FROM desk_told WHERE thread = ? AND what GLOB 'woke:*'"
        return (db.execute(ask, (whom[1],)).fetchone()[0] or 0.0) if db else 0.0


def leads_part(state: Path, about: str, *, world: World | None = None) -> Address | None:  # fmt: skip
    """Whoever leads this part of the harness (`desk.PARTS`) now, or else the whole of it."""
    if not (here := world.here if world else threads.machine()):
        return None
    world = world or desk.world(state, here)
    return _whole(world, belongs(world, (), about), None, 0).whom


def matter(state: Path, part: str, unit: str, why: str, *, about: str = "", kind: str = desk.STUCK, folder: Path | None = None, to: Address | None = None, quiet: bool = False) -> bool:  # fmt: skip
    """One matter of a ``part`` of the harness, on the desk of the project in this ``folder``, of what it is ``about`` or of the harness,
    as something that can't wait. The same text stays one, and an empty one says that it is over. If nobody leads the harness either, it
    lies there for the owner until somebody does. With ``to`` it lies with that thread. With ``quiet`` what lies there only gets the new
    words, and nobody hears of it. Without T3 nobody hears it here, and it is False."""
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
            db.executemany("UPDATE desk_asks SET over = ? WHERE id = ?", [(now, one.id) for one in old])  # fmt: skip
    if why and not same:
        desk.say(state, mine, to, unit, now, asks={kind: (why, "")})
    desk.spread(state, now)
    return True
