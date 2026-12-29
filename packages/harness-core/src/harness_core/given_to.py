"""To whom a matter of the owner was given, and whether they have begun: with a turn of their own after it, not with a message."""

import json
import re
import sqlite3
from collections import defaultdict
from collections.abc import Callable, Collection, Sequence
from pathlib import Path
from typing import Any, Final, NamedTuple
from urllib.parse import unquote

from harness_core import desk, handed, threads, who_hears, words
from harness_core.threads import Address

LATE_S: Final = 900
BUSY: Final = -1.0
"""Already at work when it was given. A real start can have the same timestamp as the note."""
_BEFORE_S: Final = 600
"""A note comes a little after the message, and the turn can have begun in between."""
BY: Final = desk.NOTICED + "given:"
_LINK: Final = re.compile("t3-thread:" + r"//v2/([^/\s)]+)/([^\s)]+)")
_READ: Final = """
SELECT g.matter, g.machine, g.thread, g.called, g.at, g.who, g.began, m.title FROM given g JOIN matters m ON m.id = g.matter
 WHERE m.thread NOT IN (SELECT thread FROM went) ORDER BY g.matter"""
_UNSEEN: Final = "Nobody can see from here whether they have begun: "
type Clock = Callable[[float], str]


class Given(NamedTuple):
    matter: int
    to: Address
    called: str
    at: float
    who: str
    began: float
    """`BUSY`, or when a turn really began. Zero if none has begun."""
    title: str
    why: str = ""
    unsure: bool = False

    def reminder(self, world: desk.World) -> tuple[Address, str, float]:
        """The same note follows the giver. Giving the matter again sets a different deadline."""
        unit = f"given to {self.called}, matter {self.matter}"
        return world.now((world.here, self.who)), unit, self.at + LATE_S


def _before(world: desk.World) -> dict[tuple[Address, str, float], str]:
    return {
        (world.now(line.lead), line.unit, line.at): line.text
        for line in world.lines
        if line.sender[0] == world.here
        and line.sender[1].startswith(BY)
        and world.mark(line.key).over < line.at
    }


def works(world: desk.World, who: Address) -> bool:
    """Whether it is in a turn. Whoever waits for a person reads nothing before the answer."""
    return world.states.get(who, world.rested.get(who)) in desk.WORKS - {threads.WAITS}


def _why(world: desk.World, who: Address, clock: Clock) -> str:
    since = "" if who_hears.takes_work(world, who) or who not in world.titles else f", since {clock(world.titles[who][1])}"  # fmt: skip
    return who_hears.reach(world, who).why + since


def _others(world: desk.World, name: str, clock: Clock, but: Address | None = None, candidates: Collection[Address] | None = None) -> tuple[list[Address], str]:  # fmt: skip
    """Who of this name can take it, and a sentence that names them."""
    name = name.casefold()
    if candidates is None:
        candidates = [who for who, (title, _) in world.titles.items() if name in (title.casefold(), desk.unit_of(title).casefold())]  # fmt: skip
    found = [who for who in candidates if who != but and who not in world.moves and who_hears.takes_work(world, who)]  # fmt: skip
    each = (f"`{who[1]}` on {world.told.get(who[0], ('another machine', 0))[0]} ({threads.one_line(world.titles[who][0], 70)}: {_why(world, who, clock)})" for who in found)  # fmt: skip
    return found, f" Of the same name: {'; '.join(each)}." if found else ""


def _address(world: desk.World, name: str) -> Address | None:
    """Resolve moves before looking locally. T3 IDs can themselves contain percent escapes. `rested` has the threads that T3
    closed by itself, without their titles."""
    if hit := _LINK.search(name):
        raw = hit[2]
        who = hit[1], raw if ":" in raw else unquote(raw)
    else:
        who = next(
            (x for x in (*world.titles, *world.rested, *world.moves) if x[1] == name),
            None,
        )
        if not who and name.startswith(("mcp:", "thread:", "node:")):
            who = world.here, name
    return threads.follow(world.moves, who) if who else None


def find(world: desk.World, name: str, closed: Callable[[str], str], clock: Clock, *, now: float | None = None) -> tuple[Address, str]:  # fmt: skip
    """The thread with this name, ID or link. `closed` says what one of this machine was called that is closed by now. A name is
    looked up in the same threads that T3 closed lately as in the shared list, also in new ones with that name."""
    if now is not None:
        target = _address(world, name)
        local = [name] if not target else [target[1]] if target[0] == world.here else []
        if not who_hears.fresh(world, also=local, since=now - handed.KEPT_S):
            raise words.Refused(
                f"Cannot check who can take it: {world.machines[world.here]}. Nothing was written."
            )
    if who := _address(world, name):
        called = desk.unit_of(world.titles[who][0] if who in world.titles else closed(who[1]) if who[0] == world.here else "")  # fmt: skip
        if who_hears.takes_work(world, who):
            return who, called or who[1]
        why = f"{called or 'That thread'} can't take it. {_why(world, who, clock)}."
        others = _others(world, called, clock, who)[1] if called else ""
    else:
        found, others = _others(world, name, clock)
        if len(found) == 1:
            return found[0], desk.unit_of(world.titles[found[0]][0])
        why = f"{len(found) or 'No open'} threads that can take it are called {name}."
    raise words.Refused(f"{why}{others} Nothing was written. Name the one that has it now with `--to ID`.")  # fmt: skip


def read(db: sqlite3.Connection, t3: Any, world: desk.World, clock: Clock) -> tuple[list[Given], list[tuple[int, float, float, float]]]:  # fmt: skip
    """Where a thread is now is asked twice. A writer that came here may be at rest before the first list, and a fresh look can
    show one more move. A thread of this machine can have begun and closed between two looks, so its turns are read by
    themselves. One that was at work when the matter was given can have read it between two steps, and nobody can see that from
    here. A beginning that was seen counts, even if T3 can't say who closed the thread. And the list can be older than the end
    of that turn."""
    raw = db.execute(_READ).fetchall()
    local: set[str] = set()
    for _, machine, thread, _, _, _, started, _ in raw:
        if started <= 0:
            to = threads.follow(world.moves, (machine, thread))
            if to[0] == world.here:
                local.add(to[1])
    if local and (
        not world.fresh or any((world.here, name) not in world.titles for name in local)
    ):
        who_hears.fresh(world, also=local)
    rows = [Given(id_, threads.follow(world.moves, (machine, thread)), *rest) for id_, machine, thread, *rest in raw]  # fmt: skip
    here = {one.to[1] for one in rows if one.to[0] == world.here and one.began <= 0}
    began: dict[Address, float] = {}
    if here:
        for id_, at in t3.execute(words.BEGAN, (json.dumps(sorted(here)),)):
            began[world.here, id_] = words._seconds(at) if isinstance(at, str) else 0  # pyright: ignore[reportPrivateUsage]
    found: list[Given] = []
    previous = None
    changed: list[tuple[int, float, float, float]] = []
    for one in rows:
        last = began.get(one.to, world.began.get(one.to))
        state, silent = (
            world.states.get(one.to, world.rested.get(one.to)),
            world.machines.get(one.to[0], "its machine has not been heard from"),
        )
        busy = one.began == BUSY
        since, why, unsure = 0.0, "", False
        if one.began > 0:
            since = one.began
        elif last and last >= one.at - _BEFORE_S and (not silent or one.to in began):
            since = last
        elif silent:
            why, unsure = _UNSEEN + silent, True
        elif busy and works(world, one.to):
            since, why = BUSY, f"is at work{f', in a turn since {clock(last)}' if last else ''}"  # fmt: skip
        elif busy and (state in (None, threads.WAITS) or state == "completed" and world.titles.get(one.to, ("", 0))[1] > one.at):  # fmt: skip
            since, why = BUSY, "was at work then"
        elif last is None and one.to[0] != world.here:
            why = (
                "the harness over there is older"
                if state
                else "it is no longer listed there"
            )
            why, unsure = _UNSEEN + why, True
        else:
            why = _why(world, one.to, clock) if state else "It was closed since, and nobody has seen it begin"  # fmt: skip
        if unsure:
            if previous is None:
                previous = _before(world)
            if one.reminder(world) in previous:
                why = f"At the last check it had not begun since {clock(one.at)}. {why}"
        found.append(one._replace(began=since, why=why, unsure=unsure))
        if since != one.began and not unsure:
            changed.append((one.matter, one.at, one.began, since))
    return found, changed


def said(one: Given, clock: Clock) -> str:
    if one.began:
        return f"{one.called} has it{f', begun at {clock(one.began)}' if one.began != BUSY else f' since {clock(one.at)} and {one.why}'}."  # fmt: skip
    return f"Given to {one.called}{' at' if one.unsure else ', not begun since'} {clock(one.at)}. {one.why}."  # fmt: skip


def tell(state: Path, world: desk.World, its: Sequence[Given], now: float, clock: Clock) -> float:  # fmt: skip
    """One line on the desk of whoever gave it, until they have begun. When somebody has to look again. A machine that is well
    can leave out the beginning or the whole thread, and only a new list can say more. One that is silent or has trouble is
    asked again."""
    from harness_core import stopped

    lines = defaultdict[Address, dict[str, tuple[str, float]]](dict)
    waits = [one for one in its if not one.began]
    again = [one.at + LATE_S for one in waits if one.at + LATE_S > now]
    if any(one.unsure and world.machines.get(one.to[0]) != "" for one in waits):
        again.append(now + stopped.EACH_S)
    due = [one for one in waits if one.at + LATE_S <= now]
    if due:
        before = _before(world) if any(one.unsure for one in due) else {}
        names = defaultdict[str, list[Address]](list)
        for who, (title, _) in world.titles.items():
            names[desk.unit_of(title).casefold()].append(who)
        for one in due:
            lead, unit, at = one.reminder(world)
            if one.unsure:
                if old := before.get((lead, unit, at)):
                    lines[lead][unit] = old, at
                continue
            others = _others(world, one.called, clock, one.to, names[one.called.casefold()])[1]  # fmt: skip
            lines[lead][unit] = (
                f"Matter {one.matter}, {one.title}. {said(one, clock)}{others}",
                at,
            )
    if not desk.tell_each(state, world, now, BY, lines):
        again.append(now + stopped.EACH_S)
    return min(again, default=0)
