import re
from collections import defaultdict
from collections.abc import Callable, Collection, Mapping
from pathlib import Path
from typing import Final, NamedTuple
from urllib.parse import unquote

from harness_core import desk, goes_on, kept_messages, readings, threads, who_hears
from harness_core.threads import Address

_BACK_S: Final = 2 * 86_400
SURE: Final = 3
HINT: Final = 5
_LEADS: Final = re.compile(r"\blead\b", re.I)
OFFERED, DOUBT, LEADS, READS = "offered", "doubt", "leads", "reads"


class One(NamedTuple):
    who: Address
    called: str
    lead: Address | None
    many: int
    last: float


def _fits(world: desk.World, names: Collection[str], called: Mapping[Address, str]) -> tuple[set[Address], Callable[[Address], bool]]:
    ids = defaultdict[str, set[Address]](set)
    for who in (*world.moves, *called):
        ids[who[1]].add(threads.follow(world.moves, who))
    exact, words = set[Address](), list[str]()
    for name in names:
        if name.startswith("t3-thread://"):
            machine, _, ident = name.rstrip("/").rpartition("/")
            exact.add(threads.follow(world.moves, (machine.rsplit("/", 1)[-1], unquote(ident))))
        elif name in ids:
            if len(ids[name]) > 1:
                raise desk.No(
                    "desk_ambiguous",
                    "That ID belongs to several machines. Use its T3 link.",
                )
            exact.update(ids[name])
        elif not name.startswith(("mcp:", "thread:")):
            words.append(name.casefold())

    def matches(who: Address) -> bool:
        return who in exact or any(word in called[who].casefold() for word in words)

    return exact, matches


def reads(who: Address, title: str) -> bool:
    return who[1].startswith(readings.OURS) or goes_on.reads(title)


def _in_project(world: desk.World, me: Address, candidates: set[Address], wait: float) -> set[Address]:
    from harness_core import neighbours, words

    place = who_hears._place  # pyright: ignore[reportPrivateUsage]
    mine = set(place(world, me)[1])
    shared, local = set[Address](), set[str]()
    for who in candidates:
        if mine and (repos := place(world, who)[1]):
            if not mine.isdisjoint(repos):
                shared.add(who)
        elif who[0] == me[0] == world.here:
            local.add(who[1])
    if not local:
        return shared
    try:
        places = words.places_of(local | {me[1]}, wait)
    except neighbours.broken():
        return shared
    if (own := places.get(me[1])) and own.project and not own.left:
        shared.update((world.here, name) for name in local if (other := places.get(name)) and not other.left and other.project == own.project)
    return shared


def _writer_units(world: desk.World, latest: Collection[desk.Line], known: readings.Known) -> set[tuple[Address, str]]:
    handed = {
        (threads.follow(world.moves, line.sender), line.unit, line.tip)
        for line in latest
        if line.ready and line.tip and line.route != desk.ONCE and threads.TICKET.fullmatch(line.unit) and not world.dealt(line)
    }
    writers = set[tuple[Address, str]]()
    for one in known.readings:
        who = threads.follow(world.moves, one.writer)
        if one.state != readings.VOID and (who, one.unit, one.tip) in handed and who_hears.started_by(world, who) not in (None, desk.NOBODY):
            writers.add((who, one.unit))
    return writers


def found(
    world: desk.World, me: Address, names: Collection[str], but: Collection[str], *, state: Path | None = None, hinting: bool = False
) -> dict[str, list[One]]:
    if any(not name.strip() for name in (*names, *but)):
        raise desk.No("desk_empty", "Give a word of the title or a thread ID.")
    if hinting and world.now(me) != me:
        return {}
    wrote: dict[Address, tuple[int, float]] = {}
    for to, (many, last) in ({} if names else kept_messages.wrote_to(me, world.at - _BACK_S)).items():
        before = wrote.get(to := threads.follow(world.moves, to), (0, 0.0))
        wrote[to] = many + before[0], max(last, before[1])
    if hinting and sum(many >= SURE for many, _ in wrote.values()) < HINT:
        return {}
    left = world.unfinished() if names else {}
    called = {who: one.unit for who, one in left.items()} | {who: title for who, (title, _) in world.titles.items()}
    lead = {who: who_hears.leads(world, who) for who in world.states.keys() | world.rested.keys() | left.keys() if who in called}
    lead |= {who: world.now(one.lead) for who, one in left.items() if not lead[who] and one.lead[1]}
    leads = {by for who, by in lead.items() if not reads(who, called[who])}
    above, up = {me}, who_hears.leads(world, me)
    exact, chosen = _fits(world, names, called)
    _, excluded = _fits(world, but, called)
    latest = world.latest()
    leads.update(
        world.now(line.lead)
        for line in latest
        if line.route != desk.ONCE
        and not line.sender[1].startswith(desk.NOTICED)
        and not world.dealt(line)
        and (line.route or line.ready or not who_hears.above(world, line.sender, line.lead))
    )
    leads.update(
        world.now(ask.lead) for ask in world.asks if ask.route != desk.ONCE and ask.kind in desk.KINDS and desk.is_thread(ask.sender) and world.open(ask)
    )
    whole = {world.now(old) for _, old, _ in world.heirs if old[0] == desk.PART}
    leads.update(world.now(old) for _, old, _ in world.heirs)
    while up and up not in above:
        above.add(up)
        up = who_hears.leads(world, up)
    candidates: list[Address] = []
    for who in lead if names else wrote:
        if who in above or who in whole or lead.get(who, me) == me or who in world.done and who not in left:
            continue
        if who in world.moving or world.machines.get(who[0]) or world.now(who) != who:
            continue
        if (names and not chosen(who)) or excluded(who):
            continue
        candidates.append(who)
    wait = desk.HOOK_S if hinting else 1
    confirmed = exact | _in_project(world, me, set(candidates) - exact, wait)
    readers, writers = set[Address](), set[tuple[Address, str]]()
    if state and len(confirmed.intersection(candidates)) >= (HINT if hinting else 1):
        its = readings.known(state, world, world.at, wait=wait)
        readers = {threads.follow(world.moves, one.reader) for one in its.readings if one.reader[1]}
        writers = _writer_units(world, latest, its)
    all_ = defaultdict[str, list[One]](list)
    for who in candidates:
        if who not in confirmed:
            continue
        title, (many, last) = called[who], wrote.get(who, (0, 0.0))
        unit, _, rest = title.partition(" · ")
        writer = (who, unit) in writers and not reads(who, rest)
        if who in readers or (not writer and reads(who, title)):
            kind = READS
        elif who in leads or (who not in exact and _LEADS.search(desk.unit_of(title))):
            kind = LEADS
        elif not lead[who]:
            continue
        else:
            kind = OFFERED if names or many >= SURE else DOUBT
        all_[kind].append(One(who, desk.unit_of(title), lead[who], many, last))
    for its in all_.values():
        its.sort(key=lambda one: (-one.many, one.called))
    return all_


def hint(state: Path, me: Address) -> str:
    world = desk.glimpse(state, me[0])
    if who_hears.subjects(world, me):
        return ""
    many = len(found(world, me, (), (), state=state, hinting=True).get(OFFERED, ()))
    if many < HINT:
        return ""
    return f"Others lead {many} of the threads that you write to, so their lines, hand-ins and stops go there. If they are yours now: `harness desk mine` shows them, and with `--yes` they are."
