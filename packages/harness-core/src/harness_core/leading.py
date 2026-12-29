"""Threads that somebody writes to and others lead: which of them can be theirs by now, so that one word is enough to say so.

On 26 December 2026 a lead was divided into parts, and of 55 lines that the threads of one part said, 50 went to somebody else.
Nobody has to list them: T3 has in its record of the lead itself to whom they wrote."""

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


def _left(world: desk.World) -> dict[Address, desk.Line | desk.Ask]:
    """What somebody has left open on a desk, one thing of each."""
    lines = [line for line in world.latest() if line.ready and not world.dealt(line)]
    asks = [ask for ask in world.asks if ask.kind in desk.KINDS and world.open(ask)]
    return {world.now(one.sender): one for one in (*asks, *lines) if one.route != desk.ONCE and not one.sender[1].startswith(desk.NOTICED)}  # fmt: skip


def _fits(
    world: desk.World, names: Collection[str], called: Mapping[Address, str]
) -> tuple[set[Address], Callable[[Address], bool]]:
    """A thread ID selects just that thread, even when somebody else quotes it in their title."""
    ids = defaultdict[str, set[Address]](set)
    for who in (*world.moves, *called):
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
        return who in exact or any(word in called[who].casefold() for word in words)

    return exact, matches


def found(world: desk.World, me: Address, names: Collection[str], but: Collection[str], *, state: Path | None = None, hinting: bool = False) -> dict[str, list[One]]:  # fmt: skip
    """The open threads that somebody else leads. With `names` those that they fit, also a closed one that has left something open, or else
    those that this one has written to."""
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
    left = _left(world) if names else {}
    called = {who: one.unit for who, one in left.items()} | {who: title for who, (title, _) in world.titles.items()}  # fmt: skip
    lead = {
        who: who_hears.leads(world, who)
        for who in world.states.keys() | world.rested.keys() | left.keys()
        if who in called
    }
    lead |= {who: world.now(one.lead) for who, one in left.items() if not lead[who] and one.lead[1]}  # fmt: skip
    leads, above, up = set(lead.values()), {me}, who_hears.leads(world, me)
    exact, chosen = _fits(world, names, called)
    _, excluded = _fits(world, but, called)
    leads.update(
        world.now(line.lead)
        for line in world.latest()
        if line.route != desk.ONCE
        and not line.sender[1].startswith(desk.NOTICED)
        and not world.dealt(line)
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
        if (
            who in above
            or who in whole
            or lead.get(who, me) == me
            or who in world.done
            and who not in left
        ):
            continue
        if who in world.moving or world.machines.get(who[0]) or world.now(who) != who:
            continue
        if who not in exact and not who_hears.together(world, me, who):
            continue
        if (names and not chosen(who)) or excluded(who):
            continue
        title, (many, last) = called[who], wrote.get(who, (0, 0.0))
        if who[1].startswith(readings.OURS) or goes_on.reads(title):
            kind = READS
        elif who in leads or (who not in exact and _LEADS.search(title)):
            kind = LEADS
        elif not lead[who]:
            continue
        else:
            kind = OFFERED if names or many >= SURE else DOUBT
        all_[kind].append(One(who, desk.unit_of(title), lead[who], many, last))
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
