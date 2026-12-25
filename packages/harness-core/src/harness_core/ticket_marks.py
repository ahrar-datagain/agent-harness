"""Which work item has the contract for a ticket, and who works on it, said on the ticket itself.

A contract and its proof lie on one machine, and Colophon knows neither. So an item that somebody starts for the same
ticket on another machine would close it as if there were none. A mark is a comment with two numbers, the item's and the
one that T3 gave its machine. It holds no text of the contract and no name of a machine, as both can be a client's.
The holder is a field that Colophon has for it: the thread and the number of its machine.
"""

import re
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, NamedTuple, cast

from harness_core import colophon_tickets, neighbours, neighbours_list, threads
from harness_core.errors import HarnessError
from harness_core.neighbours_place import FRESH_S

MoreComments = Callable[
    [colophon_tickets.ColophonStatus, str, str], Iterable[dict[str, Any]]
]

_ITEM: Final = "`([0-9a-f]{12})`"
_ON: Final = rf"Item {_ITEM} on machine `([\w-]{{1,64}})`"
_NO_T3: Final = "unknown"  # In the place of the machine's number.
_HAS: Final = re.compile(
    rf"\*\*Harness contract\*\*\n{_ON} has the contract for this ticket\."
)
_TAKES: Final = re.compile(
    rf"\*\*Harness contract taken over\*\*\n{_ON} goes on instead of ({_ITEM}(?:, {_ITEM})*)\."
)
# The second line in the comment of a close, whatever the close was worth: its item is done with the ticket. Nothing that
# somebody wrote stands before it, so a note that quotes such a line ends nothing.
_ENDS: Final = re.compile(
    rf"\*\*Harness (?:land|close-unverified)\*\* \(`[^`\n]+`\)\n- Contract: item {_ITEM}(?:\n|$)"
)
_ONE: Final = re.compile(_ITEM)


def _on(item: str) -> str:
    return f"Item `{item}` on machine `{threads.machine() or _NO_T3}`"


def has(item: str) -> str:
    return f"**Harness contract**\n{_on(item)} has the contract for this ticket."


def takes_over(item: str, others: Iterable[str]) -> str:
    named = ", ".join(f"`{one}`" for one in sorted(others))
    return f"**Harness contract taken over**\n{_on(item)} goes on instead of {named}."


def ends(item: str) -> str:
    return f"- Contract: item `{item}`"


def standing(newest_first: Iterable[str]) -> dict[str, str]:
    """The items that have the ticket's contract by now, each with the number of its machine."""
    told: list[tuple[str, str, list[str]]] = []
    for body in newest_first:
        text = body.replace("\r\n", "\n").strip()
        if one := _HAS.fullmatch(text):
            told.append((one[1], one[2], []))
        elif one := _TAKES.fullmatch(text):
            told.append((one[1], one[2], _ONE.findall(one[3])))
        elif one := _ENDS.match(text):
            told.append(("", "", [one[1]]))
    held: dict[str, str] = {}
    for item, machine, gone in reversed(told):
        for other in gone:
            held.pop(other, None)
        if item:
            held[item] = machine
    return held


def _bodies(
    issue: Mapping[str, Any],
    ticket: str,
    status: colophon_tickets.ColophonStatus,
    older: MoreComments | None,
) -> Iterator[str]:
    """Every comment of the ticket, the newest first. An answer without any names none."""
    page = cast(dict[str, Any], issue.get("comments") or {"items": []})
    yield from (one["body"] for one in page["items"])
    if cursor := page.get("next"):
        if not older:
            raise HarnessError("work_ticket_comments_unread")
        yield from (one["body"] for one in older(status, ticket, cursor))


def elsewhere(
    issue: Mapping[str, Any],
    ticket: str,
    own: str,
    status: colophon_tickets.ColophonStatus,
    older: MoreComments | None,
) -> dict[str, str]:
    """The other items that have the ticket's contract. Refuses if its comments can't be read to the end."""
    try:
        held = standing(_bodies(issue, ticket, status, older))
    except HarnessError, AttributeError, KeyError, TypeError, ValueError, OSError:
        raise HarnessError("work_ticket_comments_unread") from None
    held.pop(own, None)
    return held


# --- who works on it -----------------------------------------------------------------------------------------------------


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


class Look(NamedTuple):
    others: dict[str, str]
    # Why nobody could look, because the ticket was not reached. Empty if it was.
    unreached: str = ""
    # It was reached, and its comments could not be read to the end.
    unread: bool = False
    # Who works on it. None as long as nobody has looked.
    held: dict[str, str] | None = None


def look(
    ticket: str,
    own: str,
    workspace: str,
    *,
    older: MoreComments | None,
    binary: str | None,
) -> Look:
    """Ask the ticket. `workspace` is the ticket workspace the item belongs to, if it is known."""
    status = colophon_tickets.whoami(binary=binary)
    if not (status.authenticated and status.tickets_enabled):
        return Look({}, status.reason or "not signed in")
    if workspace and status.workspace_id != workspace:
        return Look({}, "signed in to another ticket workspace")
    try:
        issue = colophon_tickets.view_issue(ticket, binary=status.binary or None)
    except HarnessError as exc:
        # The code and not Colophon's words: those are screened by whoever holds the workspace's rules.
        return Look({}, exc.code)
    if issue is None or issue.get("key", ticket) != ticket:
        return Look({}, "its answer could not be read")
    try:
        others = elsewhere(issue, ticket, own, status, older)
        return Look(others, held=holder(issue))
    except HarnessError:
        return Look({}, unread=True)


@dataclass
class Unseen:
    """A close that nobody has compared with its ticket yet, and what the ticket then says of its holder."""

    state: Path
    mark: str
    held: dict[str, str] | None = None


def named(state: Path, others: Mapping[str, str]) -> str:
    """Where these items are, for a person: the names of the machines as far as this one knows them."""
    names: dict[str, str] = {}
    try:
        with neighbours.opened(state, 0.1) as db:
            if db:
                names = dict(db.execute("SELECT id, name FROM machines").fetchall())
    except neighbours.broken():
        pass
    here = threads.machine()
    said = [
        f"item {item} "
        + (
            "in another folder of this machine"
            if machine == here
            else f"on {names.get(machine) or f'machine {machine}'}"
            if machine != _NO_T3
            else "on a machine without T3"
        )
        for item, machine in others.items()
    ]
    return " and ".join(said)
