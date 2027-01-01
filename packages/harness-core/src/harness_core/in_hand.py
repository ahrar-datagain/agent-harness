import re
import subprocess
from collections import defaultdict
from collections.abc import Callable, Iterator, Sequence, Set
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
SHOWN: Final = 20

type Line = tuple[str, str]


def _word(name: str) -> str:
    bare = name.strip().strip("`[]#")
    if ticket_of.KEY.fullmatch(bare.upper()):
        return bare.upper()
    return bare.lower() if NUMBER.fullmatch(bare.lower()) else bare


def is_one(name: str) -> bool:
    return any(kind.fullmatch(_word(name)) for kind in (NUMBER, ticket_of.KEY))


def what(state: Path, names: Sequence[str], here: Path, now: float) -> tuple[dict[str, list[str]], list[str]]:
    words = {_word(name) for name in names}
    keys = {one for one in words if ticket_of.KEY.fullmatch(one)}
    numbers = {one for one in words if NUMBER.fullmatch(one)}
    references = {one for one in words if desk.answer_number(one)}
    looks: dict[str, Callable[[], Iterator[Line]]] = {}
    if keys or numbers or references:
        try:
            world = desk.world(state, threads.machine())
        except neighbours.broken() as exc:
            return {name: [] for name in names}, [f"what this machine knows ({type(exc).__name__})"]
        if keys or numbers:
            looks["the known faults"] = lambda: _faults(state, world, keys, numbers)
        if numbers:
            looks["the readings"] = lambda: _readings(state, world, numbers, now)
        if numbers or references:
            looks["the desks"] = lambda: _desks(state, world, numbers | references, now)
        if numbers:
            looks |= {
                "what is handed out": lambda: _handed(state, world, numbers, now),
                "the commits": lambda: _commits(state, sorted(numbers), here),
            }
    said, blind = defaultdict[str, list[str]](list), list[str]()
    for of, look in looks.items():
        try:
            for one, line in look():
                said[one].append(line)
        except neighbours.broken() as exc:
            blind.append(f"{of} ({type(exc).__name__})")
    return {name: said.get(_word(name), []) for name in names}, blind


def instead(state: Path, names: Sequence[str], here: Path, now: float) -> tuple[bool, list[str]]:
    said, blind = what(state, names, here, now)
    out = [line for lines in said.values() for line in lines]
    if blind:
        return False, [*out, f"Not read just now: {', '.join(blind)}."]
    unknown = [threads.one_line(_word(name), 90) for name, lines in said.items() if not lines]
    if keys := [one for one in unknown if ticket_of.KEY.fullmatch(one)]:
        out += [
            f"No known fault is open on {', '.join(keys)}, and this machine knows of none that is over. `harness work show {keys[0]}` asks Colophon for the ticket."
        ]
    if others := [one for one in unknown if one not in keys]:
        some = others[0] if len(others) == 1 else "NUMBER"
        out += [
            f"Nothing on this machine has the number {', '.join(others)}: no fault, reading, desk, commit or thing handed out. `harness history find {some}` looks for it in what was said."
        ]
        if all(map(NUMBER.fullmatch, others)):
            out += [f"If it is a commit of another machine: `harness radar who --commit {some} --get`."]
    return bool(names) and not unknown, out


def beside(state: Path, names: Sequence[str], here: Path, now: float) -> list[str]:
    return [line for lines in what(state, names, here, now)[0].values() for line in lines]


def _faults(state: Path, world: desk.World, keys: Set[str], numbers: Set[str]) -> Iterator[Line]:
    open_, over = older.open_(state, world), older.past(state, world)
    for key in keys:
        its, gone = sum(one.ticket == key for one in open_), [one for one in over if one.ticket == key]
        if its or gone:
            yield from ((key, line) for line in _ticket(key, its, gone))
    still = {number for one in open_ for number in one.numbers if number in numbers}
    for one in open_:
        for number in one.numbers:
            if number in numbers:
                yield (
                    number,
                    f"{number} is a known fault{f', the same as {one.id}' * (one.id != number)}, on {one.ticket or 'no ticket yet'}: {older_told.line(one).removeprefix(f'{one.id} ')}",
                )
    for one in over:
        for number in one.numbers:
            if number in numbers and number not in still:
                yield number, f"{number} was a known fault on {one.ticket}. It is over: {_became(one)}"


def _ticket(key: str, its: int, over: Sequence[older.Past]) -> Iterator[str]:
    many = f"{its or 'no'} known fault{'s' * (its != 1)} open"
    many += f" and {len(over)} that {'is' if len(over) == 1 else 'are'} over" * bool(over)
    yield f"{key} is a ticket with {many}. `harness work show {key}` reads it{f', and `harness older {key}` has the open ones' * bool(its)}."
    if not its:
        yield from (f"  {one.id}: {_became(one)}" for one in over[:SHOWN])
        if len(over) > SHOWN:
            yield f"  and {len(over) - SHOWN} more, on the ticket"


def _became(one: older.Past) -> str:
    said = {
        older.LIVE: f"its repair {one.of} is live",
        older.NONE: f"it counts as none: {one.of}",
    }.get(one.how, "somebody has ticked it on the ticket")
    return said if said.endswith((".", "…", "!", "?")) else said + "."


def _readings(state: Path, world: desk.World, numbers: Set[str], now: float) -> Iterator[Line]:
    for one in readings.known(state, world, now).readings:
        if one.id in numbers:
            yield one.id, f"{one.id} is the reading of {one.unit}, {since(now - one.when)} ago: {readings.told(one)}"


def _desks(state: Path, world: desk.World, numbers: Set[str], now: float) -> Iterator[Line]:
    left = {*numbers}
    wanted = {desk.answer_number(name) or name for name in numbers}
    unverified: dict[str, str] = {}
    for ask in world.asks:
        short = desk.answer_number(ask.id) or ask.id
        if short not in wanted:
            continue
        ordinary = ask.kind in (desk.WORD, desk.STUCK)
        original = ask._replace(id=short) if ordinary and ask.id != short else ask
        reference = desk.answer_reference(original)
        matched = {short, reference} & numbers
        if not matched:
            continue
        mark = world.mark(ask.id)
        open_ = world.open(ask)
        stands = "it was taken back" if ask.over else "it is open" if open_ else "it no longer holds"
        answered = mark.over >= ask.at > 0
        previous = ""
        unlinked = False
        if ask.kind == desk.DONT:
            stopped = world.dropped(ask)
            answered = mark.over == ask.at > 0 and not (open_ or ask.over or stopped)
            if stopped and not ask.over and mark.over == ask.at > 0 and mark.said:
                unlinked = True
                proof = world.mark(desk.objection(ask.sender, ask.id, ask.at))
                if proof.seen == proof.over == ask.at and proof.first != ask.at and stopped < proof.first <= now:
                    stands += " · the matching receipt shows a time after the stop. This does not establish when the receipt or reply was created."
        elif ordinary:
            stopped = world.dropped(ask)
            if stopped:
                stands += " · work stopped"
            reply = world.mark(reference)
            verified = (
                not ask.called
                and all(ask.sender)
                and all(ask.original or ask.lead)
                and reference != short
                and ask.id in (short, reference)
                and reply.seen == reply.over == ask.at > 0
                and bool(reply.said)
            )
            before_withdrawal = not ask.over or 0 < reply.first < ask.over + (ask.when - ask.at)
            before_stop = not stopped or 0 < reply.first < stopped
            answered = verified and not (open_ or ask.over or stopped)
            if answered:
                mark = reply
            elif verified and before_withdrawal and before_stop:
                previous = reply.said
            else:
                unlinked = any(candidate.over and candidate.said for candidate in (reply, mark, world.mark(short)))
        if answered:
            stands = f"the answer: {mark.said}" if mark.said else "it is closed"
        elif previous:
            stands += f" · previous answer: {previous}"
        left.difference_update(matched)
        for number in matched:
            yield number, f"{number} is from {ask.unit}, {since(now - ask.when)} ago: {ask.unit} {desk.KINDS.get(ask.kind, ask.kind)}: {ask.text} · {stands}"
            if unlinked:
                unverified[number] = short
    for number, short in unverified.items():
        yield number, f"A reply was saved under number {short}. Its original request could not be verified, so the text is hidden."
    for line in world.lines:
        for number in {line.short, line.key} & numbers:
            left.discard(number)
            ready = "handed in" if line.ready else "said"
            yield number, f"{number} is what {line.unit} has {ready}, {since(now - line.when)} ago: {line.text}"
    left = {one for one in left if len(one) == desk.SHORT}
    if not left:
        return
    with migration_view.opened(desk.store(state), 1) as db:
        for thread, unit, at in db.execute("SELECT thread, unit, at FROM desk_past ORDER BY at DESC") if db else ():
            if (number := desk.short(world.here, thread, unit, at)) in left:
                left.discard(number)
                yield number, f"{number} is an earlier state of {unit}, said {since(now - at)} ago. `harness desk units` has the latest."
                if not left:
                    return


def _handed(state: Path, world: desk.World, numbers: Set[str], now: float) -> Iterator[Line]:
    found = handed.world(state, world.here, now, world)
    names = {one.id: one.name for one in (*found.jobs.values(), *found.out.values())}
    long = {len(number) for number in numbers}
    for id_, name in names.items():
        for number in {id_[:size] for size in long} & numbers:
            yield number, f"{number} was handed out: {name}. `harness handed show {id_[:6]}` has what it printed, for the thread that began it."


def _commits(state: Path, numbers: Sequence[str], here: Path) -> Iterator[Line]:
    roots = dict.fromkeys(older.repositories(state).values())
    with suppress(*neighbours.broken()):
        top = parity.read(here, "rev-parse", "--show-toplevel").decode().rstrip("\n")
        roots = {radar.canonical_workspace(Path(top)): None} | roots

    def look(root: Path) -> list[Line]:
        with suppress(*neighbours.broken(), subprocess.SubprocessError):
            if not root.is_dir():
                return []
            found = {number: oid for number, oid in zip(numbers, who_has.commits_of(root, numbers), strict=True) if oid}
            if not found:
                return []
            said = parity.read(
                root, "log", "--no-walk=unsorted", "--stdin", "--date=format:%d %b", "--format=%H%x00%cd%x00%s", data="\n".join(found.values()).encode()
            )
            about = {oid: rest for oid, *rest in (row.split("\0") for row in said.decode(errors="replace").split("\n") if row)}
            return [
                (
                    number,
                    f"{number} is a commit in {root.name} of {day}: {threads.one_line(title, 160)}. `harness radar who --commit {number}` says where it lies.",
                )
                for number, oid in found.items()
                for day, title in [about[oid]]
            ]
        return []

    with ThreadPoolExecutor(8) as pool:
        for lines in pool.map(look, roots):
            yield from lines
