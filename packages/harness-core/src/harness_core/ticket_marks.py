"""Who works on a ticket, said on the ticket itself: the thread and the number of its machine, in a field of Colophon."""

from collections.abc import Callable, Collection, Iterable, Mapping
from pathlib import Path
from typing import Any, cast

from harness_core import colophon_tickets, neighbours, neighbours_list, threads
from harness_core.neighbours_place import FRESH_S

MoreComments = Callable[
    [colophon_tickets.ColophonStatus, str, str], Iterable[dict[str, Any]]
]


def holder(issue: Mapping[str, Any]) -> dict[str, str]:
    """The conversation that works on the ticket. Empty without one, or with one that nobody can be found by."""
    found: object = issue
    for name in "current_worker", "conversation":
        if not isinstance(found, Mapping):
            return {}
        found = cast(Mapping[str, object], found).get(name)
    if not isinstance(found, Mapping):
        return {}
    named = cast(Mapping[str, Any], found)
    return dict(named) if colophon_tickets.takes_conversation(named) else {}


def address(held: Mapping[str, str]) -> tuple[str, str]:
    """Its machine, and its number there. A session can come without a machine."""
    if held["kind"] == "t3":
        return held["environment_id"], held["thread_id"]
    return held.get("device", ""), held["session_id"]


def is_one_of(held: Mapping[str, str], ids: Collection[str]) -> bool:
    if not held:
        return False
    machine, number = address(held)
    return number in ids and machine in ("", threads.machine())


def open_threads(state: Path, now: float) -> dict[str, Any]:
    """One look at the open threads of all machines, for `named_in`."""
    return neighbours_list.listing(state, None, now)


def who(state: Path, held: Mapping[str, str], now: float) -> str:
    """The thread that holds the ticket, for a person. Empty if its machine says that it isn't open any more."""
    return named_in(open_threads(state, now), held, now)


def named_in(said: Mapping[str, Any], held: Mapping[str, str], now: float) -> str:
    machine, number = address(held)
    there = next((one for one in said["machines"] if one["id"] == machine), None)
    row = next(
        (
            one
            for one in said["threads"]
            if (one["environment"], one["thread"]) == (machine, number)
        ),
        None,
    )
    if held["kind"] == "t3" and there and not row:
        fresh = now - there["heard"] <= FRESH_S
        if fresh and not said["trouble"] and not there["unread"]:
            return ""
    where = there["name"] if there else f"machine {machine}" if machine else ""
    on = f" on {where}" if where else ""
    if held["kind"] == "t3":
        title = f" {neighbours.called(row)}" if row else ""
        state = row["state"] if row else ""
        way = neighbours.send(machine, number, state)
        way = f" ({way})" if way == neighbours.HELD else f", {way}"
        return f"the thread{title}{on}{way}"
    return f"a session of {held['provider']}{on}"
