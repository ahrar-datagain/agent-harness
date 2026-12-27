"""The places of a program that an order is about, beside the order as it arrives.

A helper with the places in its hands from the start read 23 % less in the same work, and with a command that it could ask 8 %
(docs/where.md). So they come by themselves, on every provider, where the message arrives: there the folder and the machine are
settled, and whoever sent it did nothing and finds the order as they wrote it. Nobody waits for them. They come after the first
step, and 107 of 114 helpers had not searched for anything until then.

Which order gets them no word can say. What its lead has given with it does: a worktree of its own, or the role of whoever builds.
Of 130 orders that were read one by one 56 of the 62 with that were wishes for a change and one was none, and of the others hardly one was. How
well the words fit doesn't tell it: a wish fits another program nearly as well.

What a person types gets none: one sentence in eight asks for a change that it names, and no sign was found that tells which."""

import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Final

from harness_core import packet, threads, where
from harness_core.memory import moments

type Row = Mapping[str, Any]

FIRST: Final = 4_000
"""So many letters of an order count beside its title. With all of it fewer files were found."""
SHORT: Final = 2_500
"""An order with fewer letters mostly says in which file the order stands."""
WAIT_S: Final = 3.0
"""So long it waits for the first map of a program. After that the map is there for the next order."""
ABOVE: Final = (
    "Where your order may belong, looked up by a program from its words, in {}. A beginning and not a list of everything: some of it"
    " won't fit, and what has to change can also lie elsewhere."
)
_FILE: Final = re.compile(r"(?:~|/)[\w./@+-]+\.(?:md|txt)\b")


def _text(order: str) -> str:
    """What the order says: its beginning, or that of the file which it names if it says little itself."""
    if len(order) >= SHORT or not (named := _FILE.search(order)):
        return order[:FIRST]
    try:
        with Path(named[0]).expanduser().open(encoding="utf-8", errors="replace") as file:  # fmt: skip
            return file.read(FIRST) or order
    except OSError, RuntimeError:
        return order


def wishes(came: moments.Came) -> list[str]:
    """What this order wants, in two or three wordings. Empty if it isn't one that begins a piece."""
    if came.first:
        return [came.title, f"{came.title}\n{_text(came.text)}"]
    name, order = packet.new_piece(came.text)
    # The title of the thread can still be that of the piece before.
    return [name, came.title, _text(order)] if order else []


def _changes(came: moments.Came, me: str) -> bool:
    """Whether whoever gets this order is to change something."""
    if moments.only_reads(came) or not moments.writes(came):
        return False
    return came.role == "implementation" or threads.got_a_folder(me)


def said(payload: Row, me: str) -> str:
    """For the hook of a turn that has just begun. Whoever calls it says what may go wrong with T3."""
    if not (body := moments.sent(payload)) or not (folder := moments.folder(payload)):
        return ""
    came = moments.arrived(me, body)
    if came is None or not (its := wishes(came)) or not _changes(came, me):
        return ""
    return where.places(Path(folder), its, ABOVE, WAIT_S)
