"""What a number is that somebody has in hand, whichever command they ask with it: a ticket, a known fault, also one that is over, a reading,
a question or line of a desk, something handed out, a commit or an old work item.

Each command that doesn't know a number itself asks here, so nobody has to know which one to ask. It reads what this machine knows already
and asks no other one. Each place is asked once, however many numbers there are."""

import json
import re
import subprocess
from collections import defaultdict
from collections.abc import Callable, Collection, Iterator, Sequence, Set
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from pathlib import Path
from typing import Final

from harness_core import (
    desk,
    handed,
    migration_view,
    neighbours,
    older,
    older_told,
    parity,
    radar,
    readings,
    threads,
    ticket_of,
    who_has,
)
from harness_core.neighbours import since

NUMBER: Final = re.compile(r"[0-9a-f]{6,40}")
_ITEM: Final = re.compile(r"LOCAL-[\w-]{1,80}")
SHOWN: Final = 20
"""So many faults of one ticket that are over."""

type Line = tuple[str, str]
"""The number, and what is said of it."""


def _word(name: str) -> str:
    """The number itself, as it stands everywhere. A quote or a bracket often comes along with it."""
    bare = name.strip().strip("`[]#")
    if ticket_of.KEY.fullmatch(bare.upper()):
        return bare.upper()
    return bare.lower() if NUMBER.fullmatch(bare.lower()) else bare


def is_one(name: str) -> bool:
    """Whether it looks like any number of ours. If not, somebody has typed something else."""
    return any(kind.fullmatch(_word(name)) for kind in (NUMBER, ticket_of.KEY, _ITEM))


def what(state: Path, names: Sequence[str], here: Path, now: float) -> tuple[dict[str, list[str]], list[str]]:  # fmt: skip
    """What each of them is, a line for each thing with this number. And what couldn't be read just now."""
    words = {_word(name) for name in names}
    keys = {one for one in words if ticket_of.KEY.fullmatch(one)}
    numbers = {one for one in words if NUMBER.fullmatch(one)}
    items = {one for one in words - keys if _ITEM.fullmatch(one)}
    looks: dict[str, Callable[[], Iterator[Line]]] = {}
    if keys or numbers:
        try:
            world = desk.world(state, threads.machine())
        except neighbours.broken() as exc:
            return {name: [] for name in names}, [f"what this machine knows ({type(exc).__name__})"]  # fmt: skip
        looks["the known faults"] = lambda: _faults(state, world, keys, numbers)
        if numbers:
            looks |= {
                "the readings": lambda: _readings(state, world, numbers, now),
                "the desks": lambda: _desks(state, world, numbers, now),
                "what is handed out": lambda: _handed(state, world, numbers, now),
                "the commits": lambda: _commits(state, sorted(numbers), here),
            }
    if items:
        looks["the old work items"] = lambda: _items(items, here)
    said, blind = defaultdict[str, list[str]](list), list[str]()
    for of, look in looks.items():
        try:
            for one, line in look():
                said[one].append(line)
        except neighbours.broken() as exc:
            blind.append(f"{of} ({type(exc).__name__})")
    return {name: said.get(_word(name), []) for name in names}, blind


def instead(state: Path, names: Sequence[str], here: Path, now: float) -> tuple[bool, list[str]]:  # fmt: skip
    """For a command that has just not known these: whether each is something else, and the lines that say it."""
    said, blind = what(state, names, here, now)
    out = [line for lines in said.values() for line in lines]
    if blind:
        return False, [*out, f"Not read just now: {', '.join(blind)}."]
    unknown = [threads.one_line(_word(name), 90) for name, lines in said.items() if not lines]  # fmt: skip
    if keys := [one for one in unknown if ticket_of.KEY.fullmatch(one)]:
        out += [f"No known fault is open on {', '.join(keys)}, and this machine knows of none that is over. `harness work show {keys[0]}` asks Colophon for the ticket."]  # fmt: skip
    if items := [one for one in unknown if one not in keys and _ITEM.fullmatch(one)]:
        out += [f"This folder has no work item {', '.join(items)}. Only the folder in which one was begun knows it."]  # fmt: skip
    if others := [one for one in unknown if one not in keys and one not in items]:
        some = others[0] if len(others) == 1 else "NUMBER"
        out += [f"Nothing on this machine has the number {', '.join(others)}: no fault, reading, desk, commit or thing handed out. `harness history find {some}` looks for it in what was said."]  # fmt: skip
        if all(map(NUMBER.fullmatch, others)):
            out += [f"If it is a commit of another machine: `harness radar who --commit {some} --get`."]  # fmt: skip
    return bool(names) and not unknown, out


def beside(state: Path, names: Sequence[str], here: Path, now: float) -> list[str]:
    """The same for a command whose own refusal says enough if it is nothing else either."""
    return [line for lines in what(state, names, here, now)[0].values() for line in lines]  # fmt: skip


def _faults(state: Path, world: desk.World, keys: Set[str], numbers: Set[str]) -> Iterator[Line]:  # fmt: skip
    open_, over = older.open_(state, world), older.past(state, world)
    for key in keys:
        its, gone = sum(one.ticket == key for one in open_), [one for one in over if one.ticket == key]  # fmt: skip
        if its or gone:
            yield from ((key, line) for line in _ticket(key, its, gone))
    still = {number for one in open_ for number in one.numbers if number in numbers}
    for one in open_:
        for number in one.numbers:
            if number in numbers:
                yield number, f"{number} is a known fault{f', the same as {one.id}' * (one.id != number)}, on {one.ticket or 'no ticket yet'}: {older_told.line(one).removeprefix(f'{one.id} ')}"  # fmt: skip
    for one in over:
        for number in one.numbers:
            if number in numbers and number not in still:
                yield number, f"{number} was a known fault on {one.ticket}. It is over: {_became(one)}"  # fmt: skip


def _ticket(key: str, its: int, over: Sequence[older.Past]) -> Iterator[str]:
    many = f"{its or 'no'} known fault{'s' * (its != 1)} open"
    many += f" and {len(over)} that {'is' if len(over) == 1 else 'are'} over" * bool(over)  # fmt: skip
    yield f"{key} is a ticket with {many}. `harness work show {key}` reads it{f', and `harness older {key}` has the open ones' * bool(its)}."  # fmt: skip
    if not its:
        yield from (f"  {one.id}: {_became(one)}" for one in over[:SHOWN])
        if len(over) > SHOWN:
            yield f"  and {len(over) - SHOWN} more, on the ticket"


def _became(one: older.Past) -> str:
    said = {
        older.LIVE: f"its repair {one.of} is live",
        older.NONE: f"it counts as none: {one.of}",
        older.OVER: f"it is gone, says {one.of}",
    }.get(one.how, "somebody has ticked it on the ticket")
    return said if said.endswith((".", "…", "!", "?")) else said + "."


def _readings(state: Path, world: desk.World, numbers: Set[str], now: float) -> Iterator[Line]:  # fmt: skip
    for one in readings.known(state, world, now).readings:
        if one.id in numbers:
            yield one.id, f"{one.id} is the reading of {one.unit}, {since(now - one.when)} ago: {readings.told(one)}"  # fmt: skip


def _desks(state: Path, world: desk.World, numbers: Set[str], now: float) -> Iterator[Line]:  # fmt: skip
    left = {*numbers}
    for ask in world.asks:
        if ask.id not in numbers:
            continue
        mark = world.marks.get(ask.id)
        stands = "it was taken back" if ask.over else "it is open"
        if mark and mark.over >= ask.at:
            stands = f"the answer: {mark.said}" if mark.said else "it is closed"
        left.discard(ask.id)
        yield ask.id, f"{ask.id} is from {ask.unit}, {since(now - ask.when)} ago: {ask.unit} {desk.KINDS.get(ask.kind, ask.kind)}: {ask.text} · {stands}"  # fmt: skip
    for line in world.lines:
        for number in {line.short, line.key} & numbers:
            left.discard(number)
            ready = "handed in" if line.ready else "said"
            yield number, f"{number} is what {line.unit} has {ready}, {since(now - line.when)} ago: {line.text}"  # fmt: skip
    # A unit has only its last state in the list. The ones before are known by when they were said, on the machine of whoever said them.
    # The desk forgets them itself after some weeks.
    left = {one for one in left if len(one) == desk.SHORT}
    if not left:
        return
    with migration_view.opened(desk.store(state), 1) as db:
        for thread, unit, at in db.execute("SELECT thread, unit, at FROM desk_past ORDER BY at DESC") if db else ():  # fmt: skip
            if (number := desk.short(world.here, thread, unit, at)) in left:
                left.discard(number)
                yield number, f"{number} is an earlier state of {unit}, said {since(now - at)} ago. `harness desk units` has the latest."  # fmt: skip
                if not left:
                    return


def _handed(state: Path, world: desk.World, numbers: Set[str], now: float) -> Iterator[Line]:  # fmt: skip
    found = handed.world(state, world.here, now, world)
    names = {one.id: one.name for one in (*found.jobs.values(), *found.out.values())}
    # The beginning of one is enough, so each is known by all its beginnings that are asked for.
    long = {len(number) for number in numbers}
    for id_, name in names.items():
        for number in {id_[:size] for size in long} & numbers:
            yield number, f"{number} was handed out: {name}. `harness handed show {id_[:6]}` has what it printed, for the thread that began it."  # fmt: skip


def _commits(state: Path, numbers: Sequence[str], here: Path) -> Iterator[Line]:
    """In the repository here and in each that this machine works in, all at once: a person has a handful of them."""
    roots = dict.fromkeys(older.repositories(state).values())
    with suppress(*neighbours.broken()):
        top = parity.read(here, "rev-parse", "--show-toplevel").decode().rstrip("\n")
        roots = {radar.canonical_workspace(Path(top)): None} | roots

    def look(root: Path) -> list[Line]:
        # One that is gone or can't be read has no commit for anybody here.
        with suppress(*neighbours.broken(), subprocess.SubprocessError):
            if not root.is_dir():
                return []
            found = {number: oid for number, oid in zip(numbers, who_has.commits_of(root, numbers), strict=True) if oid}  # fmt: skip
            if not found:
                return []
            said = parity.read(root, "log", "--no-walk=unsorted", "--stdin", "--date=format:%d %b", "--format=%H%x00%cd%x00%s", data="\n".join(found.values()).encode())  # fmt: skip
            about = {oid: rest for oid, *rest in (row.split("\0") for row in said.decode(errors="replace").split("\n") if row)}  # fmt: skip
            return [
                (number, f"{number} is a commit in {root.name} of {day}: {threads.one_line(title, 160)}. `harness radar who --commit {number}` says where it lies.")
                for number, oid in found.items()
                for day, title in [about[oid]]
            ]  # fmt: skip
        return []

    with ThreadPoolExecutor(8) as pool:
        for lines in pool.map(look, roots):
            yield from lines


def _items(items: Collection[str], here: Path) -> Iterator[Line]:
    # It takes long to load, and nearly no number is one.
    from harness_core import paths, work

    with work.open_db(paths.resolve(), radar.resolve_workspace(here), write=False) as db:  # fmt: skip
        ask = "SELECT id, title, status FROM work_items WHERE id IN (SELECT value FROM json_each(?))"  # fmt: skip
        for id_, title, status in db.execute(ask, (json.dumps([*items]),)) if db else ():  # fmt: skip
            yield id_, f"{id_} is a work item of this folder: {threads.one_line(str(title), 160)} ({status})."  # fmt: skip
