"""The time a lead has given the owner in a desk note, and when to ask whether it holds. And when something was seen."""

from __future__ import annotations

import json
import re
import sqlite3
import time
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Mapping
from contextlib import suppress
from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import Path
from typing import TYPE_CHECKING, Final, NamedTuple

from harness_core import desk, migration_view, neighbours

if TYPE_CHECKING:
    from harness_core.words import Place

_BEFORE: Final = 20 * 60
_SHORT: Final = 25 * 60
_SKEW: Final = 5 * 60
_TOGETHER: Final = 10 * 60
_MONTHS: Final[tuple[str, ...]] = tuple(
    "jan feb mar apr may jun jul aug sep oct nov dec".split()
)
_WEEK: Final[tuple[str, ...]] = tuple(
    "monday tuesday wednesday thursday friday saturday sunday".split()
)
# Whole names, or "decided 2 by 18:00" would be the second of December.
_MONTH: Final = (
    r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?"
    r"|sept?(?:ember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
)
_DATE: Final = rf"tomorrow|today|{'|'.join(_WEEK)}|\d{{1,2}}/\d{{1,2}}|\d{{1,2}} {_MONTH}|{_MONTH} \d{{1,2}}"
_LEFT: Final = re.compile(
    rf"\b({_DATE})(?: morning| afternoon| evening)?,? (?:at |by |before )?(?:about )?$"
)
_RIGHT: Final = re.compile(rf",? (?:on )?({_DATE})\b")
_TIME: Final = re.compile(r"(?<![\w:])(\d{1,2}):([0-5]\d)(?: ?([ap]m))?(?!\w|:\d)")
# A lower bound, an appointment or either end of a window.
_NOT_DUE: Final = re.compile(
    r"\b(?:after|since|from|until|not before|instead of)(?: about| the)? $"
    r"|\b(?:meeting|appointment|call)(?: with [^,.;:]*)?(?: at)? $"
    r"|\bfrom \d{1,2}:\d\d(?: ?[ap]m)? to $|\bafter [^,.;:()]*\((?:about )?$"
)


_CLOCK: Final = re.compile(
    r"[\w:./]*\d:\d[\w:./]*(?: ?[ap]\.?m\b| [A-Z]{2,5}\b)?", re.ASCII
)
_PLAIN: Final = re.compile(r"([01]?\d|2[0-3]):([0-5]\d)[.:]?", re.ASCII)


def seen_at(said: str, now: float, zone: tzinfo | None) -> float | None:
    """The latest time of day in this sentence, each as it last came by. None if one of them isn't plain, such as one with am,
    another zone or a date beside it: a hint that is missing does no harm, and a wrong one does."""
    here, times = datetime.fromtimestamp(now, UTC).astimezone(zone), list[float]()
    text = " ".join(said.split()).replace(f" {here:%Z}", "")
    for match in _CLOCK.finditer(text):
        before, after = text[: match.start()].lower(), text[match.end() :].lower()
        dated = _LEFT.search(before) or _RIGHT.match(after) or before[-2:-1].isdigit()
        if dated or not (plain := _PLAIN.fullmatch(match[0])):
            return None
        then = here.replace(hour=int(plain[1]), minute=int(plain[2]), second=0).timestamp()  # fmt: skip
        times.append(then - 86_400 * (then - now > _SKEW))
    return max(times, default=None)


def when(said: str, at: float, zone: tzinfo | None) -> float | None:
    """The earliest promise in this sentence, by the owner's clock at the time of writing."""
    text = " ".join(said.lower().split())
    wrote = datetime.fromtimestamp(at, zone)
    times: list[float] = []
    for match in _TIME.finditer(text):
        before, after = text[: match.start()], text[match.end() :]
        left = _LEFT.search(before)
        if left:
            before = before[: left.start()]
        if (not before and after.startswith(":")) or _NOT_DUE.search(before):
            continue
        hour, minute, half = int(match[1]), int(match[2]), match[3]
        if half:
            if not 1 <= hour <= 12:
                continue
            hour = hour % 12 + (12 if half == "pm" else 0)
        if hour >= 24:
            continue
        day = wrote.date()
        if date := left or _RIGHT.match(after):
            named = date[1]
            if named == "tomorrow":
                day += timedelta(days=1)
            elif named in _WEEK:
                day += timedelta(days=(_WEEK.index(named) - day.weekday()) % 7)
            elif named != "today":
                if "/" in named:
                    month, number = map(int, named.split("/"))
                else:
                    first, name = named.split()
                    if name.isdecimal():
                        first, name = name, first
                    month, number = _MONTHS.index(name[:3]) + 1, int(first)
                year = day.year + int(day.month == 12 and month == 1)
                try:
                    day = day.replace(year, month, number)
                except ValueError:
                    continue
        elif (
            wrote.hour >= 20
            and hour < 6
            and before.endswith(("by ", "before ", "about "))
        ):
            day += timedelta(days=1)
        due = datetime(
            day.year, day.month, day.day, hour, minute, tzinfo=zone
        ).timestamp()
        # A lead's report of what has just happened can be a few minutes ahead of this clock.
        if due - at >= _SKEW:
            times.append(due)
    return min(times, default=None)


class Promise(NamedTuple):
    matter: int
    thread: str
    project: str
    at: float
    said: str
    due: float
    key: str
    who: str

    @property
    def ask(self) -> float:
        return self.due if self.due - self.at < _SHORT else self.due - _BEFORE


def read(
    db: sqlite3.Connection,
    zone: tzinfo | None,
    ends: Collection[str],
    of: Collection[str] | None = None,
    project: str = "",
) -> dict[int, Promise]:
    """Only notes after the last close or wait. A note adding one more word can repeat the last sentence verbatim.
    The first note and title go along on a move, while thread and matter numbers change."""
    only = (
        ""
        if of is None
        else "AND (m.thread IN (SELECT value FROM json_each(?2)) OR (?3 <> '' AND m.project = ?3))"
    )
    args = (json.dumps([*ends]),) + (() if of is None else (json.dumps([*of]), project))
    rows = db.execute(
        f"""
        SELECT m.id, m.thread, m.project, m.title, n.at, n.said, n.who,
               (SELECT at FROM notes WHERE matter = m.id ORDER BY id LIMIT 1)
          FROM matters m CROSS JOIN notes n ON n.matter = m.id
         WHERE m.thread NOT IN (SELECT thread FROM went) {only}
           AND n.id > coalesce((SELECT max(id) FROM notes WHERE matter = m.id
                                 AND state IN (SELECT value FROM json_each(?1))), 0)
           AND n.said GLOB '*[0-9]:[0-9][0-9]*'
         ORDER BY m.id, n.id""",
        args,
    )
    found: dict[int, Promise] = {}
    for matter, thread, kept, title, at, said, who, first in rows:
        # A copy keeps the original day until the time passes. After that, the same words can promise another day.
        previous = found.get(matter)
        if previous and previous.said == said and previous.due > at:
            if previous.who != who:
                found[matter] = previous._replace(who=who)
            continue
        if due := when(said, at, zone):
            key = desk.key(f"promise {first} {title}", str(due))
            found[matter] = Promise(matter, thread, kept, at, said, due, key, who)
    return found


def behind(one: Promise | None, now: float, clock: Callable[[float], str]) -> str:
    if not one:
        return ""
    if now >= one.due:
        return f" Late since {clock(one.due)} ({neighbours.since(now - one.due)})."
    return f" Promised for {clock(one.due)}."


def _question(one: Promise, now: float, clock: Callable[[float], str]) -> str:
    due = clock(one.due)
    what = (
        f'At {clock(one.at)} the owner was told about matter {one.matter}: "{one.said}"'
    )
    if now >= one.due:
        return f"{what} {due} has passed. Is it done? If not, tell the owner the new time now and note it."
    return (
        f"{what} Does {due} hold? If not, tell the owner the new time now and note it."
    )


def _batch(pending: Collection[Promise], now: float) -> list[Promise]:
    """At the first warning, bring the next ten minutes together. Never ask a short notice question before its time."""
    if not any(one.ask <= now for one in pending):
        return []
    return sorted(
        (
            one
            for one in pending
            if one.ask <= now or one.ask <= now + _TOGETHER and one.ask < one.due
        ),
        key=lambda one: (one.due, one.matter),
    )


def _pending(
    state: Path, world: desk.World, all_: Iterable[Promise], now: float
) -> list[Promise]:
    """A missed alarm comes back after sleep. A deadline long past when this first ran must not wake anybody."""
    start = desk.key("first promises", world.here)
    since = world.mark(start).first
    if not since:
        desk.note(state, [start], now, wait=desk.HOOK_S)
        since = now
        world.marks[start] = desk.Mark(now, 0, "", now)
    return [
        one for one in all_ if one.due >= since - 3600 and not world.mark(one.key).seen
    ]


def _lines(
    state: Path,
    lead: str,
    batch: Collection[Promise],
    now: float,
    clock: Callable[[float], str],
    room: int | None = None,
) -> dict[str, str]:
    """Reserve the same questions for a step and a wake. If the step is full, the rest keep their turn."""
    from harness_core import who_hears

    lines: dict[str, str] = {}
    for one in batch:
        line = _question(one, now, clock)
        if room is not None:
            if len(line) > room:
                break
            room -= len(line) + 1
        lines[one.key] = line
    if not lines:
        return {}
    keys = who_hears.claim(state, lead, "promise", lines, now, at_step=room is not None)
    return {key: lines[key] for key in keys}


def _told(state: Path, lead: str, lines: Mapping[str, str], now: float) -> None:
    from harness_core import who_hears

    if lines:
        desk.note(state, lines, now)
    who_hears.claimed(state, lead, "promise", lines, now)


def between(
    state: Path,
    world: desk.World,
    me: str,
    mine: Collection[Promise],
    now: float,
    room: int,
    clock: Callable[[float], str],
) -> str:
    """The next look may be the first one after everybody has gone to rest."""
    from harness_core import stopped

    if not mine:
        return ""
    pending = _pending(state, world, mine, now)
    soon = min((one.ask for one in pending if one.ask > now), default=0)
    if soon:
        alarm = 0.0
        with suppress(FileNotFoundError):
            alarm = stopped.alarm(state).stat().st_mtime
        if not now < alarm <= soon:
            stopped.look_again(state, f"promise:{me}", soon, wait=desk.HOOK_S)
    lines = _lines(state, me, _batch(pending, now), now, clock, room)
    if lines:
        # Already marked as read. A timeout during the announcement must not take the question with it.
        with suppress(migration_view.Late):
            desk.spread(state, now)
    return "\n".join(lines.values())


def addressed(
    db: sqlite3.Connection,
    world: desk.World,
    promises: Collection[Promise],
    places: Callable[[set[str]], Mapping[str, Place]],
) -> dict[str, list[Promise]]:
    """Ask whoever made the promise, then the lead of the matter, then a lead who inherited it at a turn start.
    Each may have handed over their desk. The note stays in its project and on the machine that holds its list."""
    owners = {one.thread for one in promises}
    heirs: dict[str, list[str]] = defaultdict(list)
    ask = "SELECT old, thread FROM heirs WHERE old IN (SELECT value FROM json_each(?)) ORDER BY thread"
    for old, lead in db.execute(ask, (json.dumps([*owners]),)):
        heirs[old].append(lead)
    names = (
        owners
        | {one.who for one in promises}
        | {lead for group in heirs.values() for lead in group}
    )
    now = {name: world.now((world.here, name)) for name in names}
    where = places(
        names | {name for machine, name in now.values() if machine == world.here}
    )
    found: dict[str, list[Promise]] = defaultdict(list)
    for one in promises:
        owner = where.get(one.thread)
        if owner and owner.left:
            continue
        project = owner.project if owner else one.project
        for name in dict.fromkeys((one.who, one.thread, *heirs[one.thread])):
            machine, lead = now[name]
            if machine != world.here:
                if name == one.thread:
                    break
                continue
            here = where.get(lead)
            if not here or here.gone:
                continue
            if lead != one.thread and (not project or here.project != project):
                continue
            if name not in (one.who, one.thread) and not here.main:
                continue
            found[lead].append(one)
            break
    return found


def wake(
    state: Path,
    world: desk.World,
    now: float,
    by_lead: Mapping[str, list[Promise]],
    clock: Callable[[float], str],
) -> float:
    """One message per resting lead. Return when the next alarm is needed, including a retry if a wake failed."""
    from harness_core import stopped, who_hears

    began = time.monotonic()
    waits: list[float] = []
    # harness: allow-loop-io one message per lead that rests, with all its matters, bounded by LONG_S
    for lead, mine in by_lead.items():
        pending = _pending(state, world, mine, now)
        waits.extend(one.ask for one in pending if one.ask > now)
        if not (batch := _batch(pending, now)):
            continue
        to = world.here, lead
        if time.monotonic() - began > stopped.LONG_S or (
            not world.fresh and not who_hears.fresh(world)
        ):
            waits.append(now + stopped.EACH_S)
            continue
        how = who_hears.reach(world, to).how
        if how != who_hears.WAKE:
            if how == who_hears.STEP:
                waits.append(now + stopped.EACH_S)
            continue
        lines = _lines(state, lead, batch, now, clock)
        head = "From the harness, not from your user. Check the times you gave the owner (`harness desk open`)."
        if lines and who_hears.wake(state, world, to, lines, now, head):
            _told(state, lead, lines, now)
        else:
            if lines:
                _told(state, lead, {}, now)
            waits.append(now + stopped.EACH_S)
    return min(waits, default=0)
