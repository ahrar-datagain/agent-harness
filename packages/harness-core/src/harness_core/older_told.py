import json
import re
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any, Final, NamedTuple

from harness_core import desk, files, kept_messages, older, readings, threads, ticket_back, who_hears
from harness_core.errors import HarnessError
from harness_core.neighbours_list import digest
from harness_core.older import GRAVE, WEIGHTS, Fault, Open
from harness_core.threads import Address

_SHOWN: Final = 5
_REVISION: Final = re.compile(r"[a-f0-9]{40}(?:[a-f0-9]{24})?")


def _file(state: Path) -> Path:
    return state / "older" / "places.json"


def places(state: Path, world: desk.World) -> None:
    by = defaultdict[str, dict[str, list[Any]]](dict)
    for one in sorted(older.open_(state, world), key=lambda one: (WEIGHTS.index(one.weight), one.id)):
        if one.path and one.repo:
            by[one.repo].setdefault(one.path, []).append([*one])
    data = json.dumps(by, sort_keys=True).encode()
    if files.read_bytes(_file(state)) != data:
        files.atomic_write(_file(state), data, durable=False)


def line(one: Open) -> str:
    where = one.place or f"line {one.line}" * bool(one.line)
    ready = f" Its repair {one.commit[:12]} isn't live yet." if one.commit else ""
    return f"{one.id} {one.weight}" + f", {where}" * bool(where) + f": {one.what.rstrip('.')}.{ready}"


def at_file(state: Path, folder: Path, used: str, changed: str) -> str:
    with suppress(OSError, ValueError):
        data = files.read_bytes(_file(state))
        there: Mapping[str, Mapping[str, Sequence[Sequence[Any]]]] = json.loads(data or b"{}")
        hits = {repo: [path for path in its if path in used] for repo, its in there.items()}
        if not any(hits.values()):
            return ""
        mine = desk.works_in(folder)
        out: list[str] = []
        for repo in mine & hits.keys():
            for path in hits[repo]:
                its = [Open(*row) for row in there[repo][path]]
                out += _said(path, its) if path in changed else _short(path, its)
        return "\n".join(out)
    return ""


def _short(path: str, its: Sequence[Open]) -> list[str]:
    grave = Counter(one.weight for one in its if one.weight in GRAVE)
    if not grave:
        return []
    many = ", ".join(f"{grave[weight]} {weight}" for weight in GRAVE if grave[weight])
    tickets = " and ".join(sorted({one.ticket for one in its if one.weight in GRAVE} - {""}))
    return [f"Known faults in {path}: {many}{f', in {tickets}' * bool(tickets)}. You read them with your first change there."]


def _said(path: str, its: Sequence[Open]) -> list[str]:
    tickets = sorted({one.ticket for one in its} - {""})
    where = f" They stand in {' and '.join(tickets)}." if tickets else ""
    head = f"Known faults in {path}, from before your work.{where} If you change such a function, repair it along and put its number into the commit on a line of its own, as in `Mends: {its[0].id}`."
    more = f"And {len(its) - _SHOWN} with less weight: `harness older {tickets[0] if tickets else ''}`.".replace(" `.", "`.") if len(its) > _SHOWN else ""
    return [head, *map(line, its[:_SHOWN]), *([more] if more else [])]


class Notice(NamedTuple):
    number: str
    item: str
    filed: str
    repo: str
    ticket: str
    observed: str
    at: float
    weight: str
    evidence: str
    order: str = ""


def corroboration(one: Fault) -> str:
    title, note = older.said(one._replace(item="", ids="", more="", named=""))
    return "Also reported " + " ".join(f"{title} · {note}".split())


def observation(reader: Sequence[str], repo: str, revision: str) -> str:
    return digest([reader, repo, revision])


def writers(state: Path, world: desk.World, pending: dict[str, Notice], who: Mapping[str, Sequence[Address]]) -> dict[str, Address]:
    lines = [line for line in world.latest() if line.ready and not world.dealt(line)]
    try:
        known = readings.known(state, world, world.at, {line.tip for line in lines})
    except readings.broken():
        return {}
    holders = {key: set(people) for key, people in who.items()}
    active = defaultdict[tuple[str, str, str], list[desk.Line]](list)
    for line in lines:
        if threads.follow(world.moves, line.sender) in holders.get(line.ticket, ()):
            active[line.ticket, desk.repo_of(world, line), line.tip].append(line)
    orders = defaultdict[tuple[str, str], list[readings.Reading]](list)
    for order in known.readings:
        if (
            order.state != readings.VOID
            and all(order.reader)
            and all(order.lead)
            and order.repo
            and order.ticket
            and order.began
            and _REVISION.fullmatch(order.tip)
        ):
            for revision in {order.base, order.tip}:
                if _REVISION.fullmatch(revision):
                    orders[observation(order.reader, order.repo, revision), order.ticket].append(order)
    found: dict[str, Address] = {}
    groups = defaultdict[tuple[str, str], list[str]](list)
    for key, notice in pending.items():
        groups[notice.observed, notice.ticket].append(key)
    for group, keys in groups.items():
        matches = orders.get(group, ())
        if len(matches) != 1:
            continue
        one = matches[0]
        writer = threads.follow(world.moves, one.writer)
        current = active.get((one.ticket, one.repo, one.tip), ())
        stamp = digest([one.id, one.writer, one.unit, one.repo, one.base, one.tip, one.reader, one.ticket, one.began])
        shift = world.readings.get(one.reader[0], (0, {}))[0] if one.reader[0] != world.here else 0
        eligible = (
            len(current) == 1
            and (line := current[0]).unit == one.unit
            and 0 < line.said == one.handed <= one.when <= world.at
            and who_hears.same(world, line.sender, one.writer)
            and world.now(line.lead) == world.now(one.lead)
            and writer in world.states
            and world.now(writer) == writer
            and writer not in (world.now(one.reader), world.now(one.lead))
            and writer not in world.queue_held
            and writer not in world.moving
            and writer not in world.done
            and writer[0] not in world.unread
            and who_hears.reach(world, writer).how in (who_hears.STEP, who_hears.WAKE)
            and not known.stopped(world.now(one.lead), one.unit)
        )
        for key in keys:
            notice = pending[key]
            if notice.repo != one.repo or not one.began <= notice.at <= (one.ended or world.at) - shift:
                continue
            if notice.order and notice.order != stamp:
                continue
            if not notice.order:
                pending[key] = notice._replace(order=stamp)
            if eligible:
                found[key] = writer
    return found


def sends(state: Path, world: desk.World, who: Address, what: str, text: str, now: float) -> bool:
    if who_hears.reach(world, who).how not in (who_hears.STEP, who_hears.WAKE):
        return False
    with suppress(HarnessError, OSError, sqlite3.Error):
        return bool(ticket_back.hands(state, world, [who], f"older {what}", text, now))
    return False


def given(key: str, its: Sequence[Fault], due: bool) -> str:
    head = f"A reader has found this in your piece {key}. It holds nothing up and is due today:" if due else f"These known faults are yours in {key}:"
    rows: list[str] = []
    for one in its[:_SHOWN]:
        where = f" Where: {one.path}:{one.line} {one.place}." if one.path else ""
        when = f" When: {one.day}" if one.day else ""
        rows.append(older.cut(f"- {one.id} {one.weight}: {one.what}{where}{when}", 1200))
    if len(its) > _SHOWN:
        rows.append(f"Showing {_SHOWN} of {len(its)} reports.")
    text = "\n".join(
        [
            head,
            *rows,
            f"All findings and their evidence are on {ticket_back.address(key)}. List the open ones with `harness older {key}`.",
            "Do the steps of each first. What doesn't happen, or what nothing here has, gets no code: "
            f'`harness older no {its[0].id} "because ..."`. What has one cause is repaired once, at the place where they meet. If you are changing such a function '
            f"now, repair it in your piece, else in a commit of its own. On a line of its own in the message of that commit: `Mends: {its[0].id}`. "
            "Its line in the ticket is ticked by itself once that is live.",
            "If you can't take them, tell your lead now, so that somebody else does.",
        ]
    )
    if len(its) > _SHOWN:
        envelope = f"{kept_messages.AGENT}\n\n{kept_messages.OURS} [000000000000]\n{text}\nOther numbers for you:"
        room = kept_messages.LARGEST - len(envelope.encode("utf-16-le", "surrogatepass")) // 2
        if len(its) - _SHOWN <= room:
            numbers = "".join(f" {one.id}" for one in its[_SHOWN:])
            if len(numbers.encode("utf-16-le", "surrogatepass")) // 2 <= room:
                text += "\nOther numbers for you:" + numbers
    return text
