"""The places of a program that an order is about, beside the order as it arrives.

A helper with the places in its hands from the start read 23 % less in the same work, and with a command that it could ask 8 %
(docs/where.md). So they come by themselves, on every provider, where the message arrives: there the folder and the machine are
settled, and whoever sent it did nothing and finds the order as they wrote it. Nobody waits for them. They come after the first
step, and 107 of 114 helpers had not searched for anything until then.

Which order gets them no word can say. What its lead has given with it does: a worktree of its own, or the role of whoever builds.
Of 130 orders that were read one by one 56 of the 62 with that were wishes for a change and one was none, and of the others hardly one was. How
well the words fit doesn't tell it: a wish fits another program nearly as well.

All others get only what their message names itself (`where_named`): what a person types, and an order to look at something. For them the best
places were wrong more often than right: right in 18 of 107 sentences and 6 of 21 orders, and in 57 of 90 orders to change something. No sign was
found that tells which."""

import re
from collections.abc import Mapping
from contextlib import suppress
from pathlib import Path
from typing import Any, Final

from harness_core import migration_view, neighbours, packet, threads, where, where_named
from harness_core.memory import moments

type Row = Mapping[str, Any]

FIRST: Final = 4_000
"""So many letters of an order count beside its title. With all of it fewer files were found."""
SHORT: Final = 2_500
"""An order with fewer letters mostly says in which file more of it stands. That file adds a wording, and takes nothing away."""
WAIT_S: Final = 3.0
"""The whole question has this long. A map already begun goes on for the next order."""
ABOVE: Final = (
    "Where your order may belong, looked up by a program from its words, in {}. A beginning and not a list of everything: some of it"
    " won't fit, and what has to change can also lie elsewhere."
)
_FILE: Final = re.compile(r"(?<![\w.])(?:~|/)[\w./@+-]+\.(?:md|txt)\b")


def _named(order: str) -> str:
    """The beginning of the first document that a short order names and that can be read here."""
    for name in _FILE.findall(order) if len(order) < SHORT else ():
        with suppress(OSError, RuntimeError):
            with Path(name).expanduser().open(encoding="utf-8", errors="replace") as file:  # fmt: skip
                if text := file.read(FIRST):
                    return text
    return ""


def wishes(came: moments.Came) -> list[str]:
    """What this order wants, in two or three wordings, its own words first. Empty if it isn't one that begins a piece. In a
    later piece the title of the thread can still be that of the one before."""
    name, order = (came.title, came.text) if came.first else packet.new_piece(came.text)  # fmt: skip
    if not order:
        return []
    more = [order[:FIRST], *filter(None, [_named(order)])]
    return [name, *(f"{name}\n{text}" for text in more)]


def _changes(came: moments.Came, me: str) -> bool:
    """Whether whoever gets this order is to change something."""
    if moments.only_reads(came) or not moments.writes(came):
        return False
    return came.role == "implementation" or threads.got_a_folder(me)


def said(payload: Row, me: str) -> str:
    """One limit for the whole hook, including the T3 lookup and the work on changed files."""

    def answer() -> str:
        with suppress(*neighbours.broken(), LookupError):
            if not (folder := moments.folder(payload)):
                return ""
            message = moments.asked(payload)
            if body := moments.sent(payload):
                came = moments.arrived(me, body) if me else None
                if came and (its := wishes(came)) and _changes(came, me):
                    return where.places(Path(folder), its, ABOVE, WAIT_S)
                message = came.text if came else body
            return where_named.said(Path(folder), message, WAIT_S)
        return ""

    return migration_view.in_time(answer, "where", WAIT_S)
