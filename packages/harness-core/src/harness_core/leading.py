"""Threads that somebody writes to and others lead: which of them can be theirs by now, so that one word is enough to say so.

On 26 December 2026 a lead was divided into parts, and of 55 lines that the threads of one part said, 50 went to somebody else.
Nobody has to list them: T3 has in its record of the lead itself to whom they wrote."""

import re
from collections import defaultdict
from collections.abc import Callable, Collection
from pathlib import Path
from typing import Final, NamedTuple
from urllib.parse import unquote

from harness_core import desk, goes_on, kept_messages, readings, threads, who_hears
from harness_core.threads import Address

_BACK_S: Final = 2 * 86_400
SURE: Final = 3
"""So many messages in two days. Whoever got fewer may only have been asked something."""
HINT: Final = 5
_LEADS: Final = re.compile(r"\blead\b", re.I)
OFFERED, DOUBT, LEADS, READS = "offered", "doubt", "leads", "reads"


class One(NamedTuple):
    who: Address
    called: str
    lead: Address | None
    many: int
    last: float


def _fits(
    world: desk.World, names: Collection[str]
) -> tuple[set[Address], Callable[[Address], bool]]:
    """A thread ID selects just that thread, even when somebody else quotes it in their title."""
    ids = defaultdict[str, set[Address]](set)
    for who in (*world.moves, *world.titles):
        ids[who[1]].add(threads.follow(world.moves, who))
    exact, words = set[Address](), list[str]()
    for name in names:
        if name.startswith("t3-thread://"):
            machine, _, ident = name.rstrip("/").rpartition("/")
            exact.add(
                threads.follow(
                    world.moves, (machine.rsplit("/", 1)[-1], unquote(ident))
                )
            )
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
        return who in exact or any(
            word in world.titles[who][0].casefold() for word in words
        )

    return exact, matches


def found(world: desk.World, me: Address, names: Collection[str], but: Collection[str], *, state: Path | None = None, hinting: bool = False) -> dict[str, list[One]]:  # fmt: skip
    """The open threads that somebody else leads. With `names` those that they fit, or else those that this one has written to."""
    if any(not name.strip() for name in (*names, *but)):
        raise desk.No("desk_empty", "Give a word of the title or a thread ID.")
    if hinting and world.now(me) != me:
        return {}
    wrote: dict[Address, tuple[int, float]] = {}
    for to, (many, last) in (
        {} if names else kept_messages.wrote_to(me, world.at - _BACK_S)
    ).items():
        before = wrote.get(to := threads.follow(world.moves, to), (0, 0.0))
        wrote[to] = many + before[0], max(last, before[1])
    if hinting and sum(many >= SURE for many, _ in wrote.values()) < HINT:
        return {}
    lead = {
        who: who_hears.leads(world, who)
        for who in world.states.keys() | world.rested.keys()
        if who in world.titles
    }
    leads, above, up = set(lead.values()), {me}, who_hears.leads(world, me)
    exact, chosen = _fits(world, names)
    _, excluded = _fits(world, but)
    # A desk can still hold work after its last writer has settled. An addressed note alone appoints nobody.
    leads.update(
        world.now(line.lead)
        for line in world.latest()
        if line.route != desk.ONCE
        and not line.sender[1].startswith(desk.NOTICED)
        and world.mark(line.key).over < line.at
        # Before routes were recorded, a lead also left postponements on its writer's desk.
        and (
            line.route
            or line.ready
            or not who_hears.above(world, line.sender, line.lead)
        )
    )
    leads.update(
        world.now(ask.lead)
        for ask in world.asks
        if ask.route != desk.ONCE and world.open(ask)
    )
    whole = {world.now(old) for _, old, _ in world.heirs if old[0] == desk.PART}
    leads.update(world.now(old) for _, old, _ in world.heirs)
    while up and up not in above:
        above.add(up)
        up = who_hears.leads(world, up)
    all_ = defaultdict[str, list[One]](list)
    for who in lead if names else wrote:
        # Whoever is above this one can't be led by it.
        if who in above or who in whole or lead.get(who, me) == me or who in world.done:
            continue
        if who in world.moving or world.machines.get(who[0]) or world.now(who) != who:
            continue
        if who not in exact and not who_hears.together(world, me, who):
            continue
        if (names and not chosen(who)) or excluded(who):
            continue
        title, (many, last) = world.titles[who][0], wrote.get(who, (0, 0.0))
        if who[1].startswith(readings.OURS) or goes_on.reads(title):
            kind = READS
        elif who in leads or (who not in exact and _LEADS.search(title)):
            kind = LEADS
        elif not lead[who]:
            # Neither an owner conversation nor missing lineage is evidence of an assignable writer.
            continue
        else:
            kind = OFFERED if names or many >= SURE else DOUBT
        all_[kind].append(One(who, desk.unit_of(title), lead[who], many, last))
    # A shared reader may have an ordinary title. A hook needs the reader list only for a viable suggestion.
    offered = all_.get(OFFERED, [])
    if state and len(offered) >= (HINT if hinting else 1):
        its = readings.known(state, world, world.at, wait=desk.HOOK_S if hinting else 1)
        readers = {
            threads.follow(world.moves, one.reader)
            for one in its.readings
            if one.reader[1]
        }
        if readers:
            del all_[OFFERED]
            for one in offered:
                all_[READS if one.who in readers else OFFERED].append(one)
    for its in all_.values():
        its.sort(key=lambda one: (-one.many, one.called))
    return all_


def hint(state: Path, me: Address) -> str:
    """For whoever has just written to somebody. A new lead of a part knows of this only if it is told."""
    many = len(
        found(desk.glimpse(state, me[0]), me, (), (), state=state, hinting=True).get(
            OFFERED, ()
        )
    )
    if many < HINT:
        return ""
    return f"Others lead {many} of the threads that you write to, so their lines, hand-ins and stops go there. If they are yours now: `harness desk mine` shows them, and with `--yes` they are."
