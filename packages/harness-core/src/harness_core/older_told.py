"""Who hears of a known fault: whoever opens the file in which it is, before they change it, and by a message whoever has it now.

What stands where lies in one small file, which every machine writes anew when something has changed. A step reads only that. That nobody
is told a thing twice is the work of `said_once`, which knows what stands in each conversation."""

import json
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any, Final

from harness_core import desk, files, older, ticket_back, who_hears
from harness_core.errors import HarnessError
from harness_core.older import GRAVE, WEIGHTS, Open
from harness_core.threads import Address

_SHOWN: Final = 5
"""So many faults of one file are named, the gravest first. The ticket has all of them."""


def _file(state: Path) -> Path:
    return state / "older" / "places.json"


def places(state: Path, world: desk.World) -> None:
    """What stands where, for the steps of this machine."""
    by = defaultdict[str, dict[str, list[Any]]](dict)
    for one in sorted(older.open_(state, world), key=lambda one: (WEIGHTS.index(one.weight), one.id)):  # fmt: skip
        if one.path and one.repo:
            by[one.repo].setdefault(one.path, []).append([*one])
    data = json.dumps(by, sort_keys=True).encode()
    if files.read_bytes(_file(state)) != data:
        files.atomic_write(_file(state), data, durable=False)


def line(one: Open) -> str:
    where = one.place or f"line {one.line}" * bool(one.line)
    ready = f" Its repair {one.commit[:12]} isn't live yet." if one.commit else ""
    return f"{one.id} {one.weight}" + f", {where}" * bool(where) + f": {one.what.rstrip('.')}.{ready}"  # fmt: skip


def at_file(state: Path, folder: Path, used: str, changed: str) -> str:
    """The known faults in the files that this step has changed, and for one that it has only opened, that there are grave ones. Of the letters
    that conversations would have read in three days 98 % were about files that they never changed. `used` and `changed` are what the
    tools were given. Nothing in most steps, after a look for a few hundred names in a short text."""
    with suppress(OSError, ValueError):
        data = files.read_bytes(_file(state))
        there: Mapping[str, Mapping[str, Sequence[Sequence[Any]]]] = json.loads(data or b"{}")  # fmt: skip
        hits = {repo: [path for path in its if path in used] for repo, its in there.items()}  # fmt: skip
        if not any(hits.values()):
            return ""
        # Two projects can have a file of one name.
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
    tickets = " and ".join(sorted({one.ticket for one in its if one.weight in GRAVE} - {""}))  # fmt: skip
    return [f"Known faults in {path}: {many}{f', in {tickets}' * bool(tickets)}. You read them with your first change there."]  # fmt: skip


def _said(path: str, its: Sequence[Open]) -> list[str]:
    tickets = sorted({one.ticket for one in its} - {""})
    where = f" They stand in {' and '.join(tickets)}." if tickets else ""
    head = f"Known faults in {path}, from before your work.{where} If you change such a function, repair it along and put its number into the commit on a line of its own, as in `Mends: {its[0].id}`."  # fmt: skip
    more = f"And {len(its) - _SHOWN} with less weight: `harness older {tickets[0] if tickets else ''}`.".replace(" `.", "`.") if len(its) > _SHOWN else ""  # fmt: skip
    return [head, *map(line, its[:_SHOWN]), *([more] if more else [])]


# ---- By a message --------------------------------------------------------------------------------------------------------


def sends(state: Path, world: desk.World, who: Address, what: str, text: str, now: float) -> bool:  # fmt: skip
    """One message to a thread on any machine, once for the same `what`. False if it can't hear anything now."""
    if who_hears.reach(world, who).how not in (who_hears.STEP, who_hears.WAKE):
        return False
    with suppress(HarnessError):
        ticket_back.hands(state, world, [who], f"older {what}", text, now)
        return True
    return False


def given(key: str, its: Sequence[older.Fault], due: bool, several: bool = False) -> str:  # fmt: skip
    """What whoever has these faults now reads. `several` work on this ticket, and none of them is known to change these files."""
    head = (
        f"A reader has found this in {key}, on which several of you work. Whoever has written it takes it, and the others leave it:"
        if several
        else f"A reader has found this in your piece {key}. It holds nothing up and is due today:"
        if due
        else f"You work where these known faults are, so they are yours. They stand in {ticket_back.address(key)} ({key}):"
    )
    rows = [f"- {one.id} {one.weight}: {one.what} Where: {one.path}:{one.line} {one.place}. {f'When: {one.day}' * bool(one.day)}".strip() for one in its]  # fmt: skip
    return "\n".join(
        [
            head,
            *rows,
            "Look first whether each is real. What has one cause is repaired once, at the place where they meet. If you are changing such a function "
            f"now, repair it in your piece, else in a commit of its own. On a line of its own in the message of that commit: `Mends: {its[0].id}`. "
            "Its line in the ticket is ticked by itself once that is live.",
            f'If one is no fault: `harness older no {its[0].id} "because ..."`. If you can\'t take them, tell your lead now, so that somebody else does.',
        ]
    )
