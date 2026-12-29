"""What a message says that gives a helper its next piece: that it does, what it calls the piece, its ticket and the order.

Until 29 December 2026 the harness put a packet around such a message. It still lies in T3 like that, and `order_of` takes the order out."""

import re
from collections.abc import Collection
from typing import Final

from harness_core import readings, ticket_of

_KIND: Final = r"(?:piece|task|unit(?! tests?\b)|job|order)"
_GIVES: Final = re.compile(
    rf"\byour (?:new|next) {_KIND}\b|\b(?:new|next) {_KIND}(?: of work)? for you\b|\b(?:this is|gives you|here is) a new {_KIND}\b"
    rf"|^\W*(?:the )?(?:new|next) {_KIND}\b",
    re.I | re.M,
)
_LATER: Final = re.compile(
    rf"\badds?\b.{{0,20}}\bnext {_KIND}\b|\bcomes? first\b|\bnext {_KIND},? (?:after|once|when)\b|\bkeep it for later\b",
    re.I | re.S,
)
"""It only says what comes afterwards. The piece at hand goes on."""
_FEW: Final = 700
"""How a message begins says what it is. What it quotes further down doesn't."""


def gives_piece(text: str) -> bool:
    """Whether this message gives a new piece, by how it begins."""
    top = _plain(text)[:_FEW]
    its = _GIVES.search(top)
    return bool(its and not _LATER.search(_paragraph(top, its)) and not readings.marked(top[: its.end()]))  # fmt: skip


def _paragraph(text: str, at: re.Match[str]) -> str:
    """The one in which it stands. What comes after it can speak of anything."""
    begins, ends = text.rfind("\n\n", 0, at.start()), text.find("\n\n", at.end())
    return text[begins + 1 : ends if ends >= 0 else None]


def _called(text: str) -> tuple[str, str]:
    """What an order says after it has said that it gives a piece, and in it what stands after a colon or in bold. An order can speak
    of another piece before it comes to that."""
    gives = _GIVES.search(text)
    rest = text[gives.end() :][:_FEW] if gives else text[:_FEW]
    told = re.search(r"(?::\s*|\*\*)([^\n]+)", rest)
    return rest, told[1] if told else ""


_ANEW: Final = "You begin anew here. "
_LONG: Final = re.compile(r" <!-- the message below has (\d+) letters -->$")
"""At the end of our own first line. A message can have every line of a packet in it, also a whole one that it quotes or goes on with. So
nothing in it can say where it ends, and only this does."""
_BELOW: Final = "\n\n---\n\n"
"""Between the message and its packet."""
_HEADS: Final = "What a person has said about it|The files and lines|What has been decided|How you handed it in|The piece before|The first order in this thread|The checkout|How it was checked last"
_PACKETS: Final = (
    re.compile(
        rf"{_BELOW}(?:## (?:{_HEADS}|Your order for this piece)|Not shown here\. )"
    ),
    re.compile(rf"{_BELOW}## (?:{_HEADS})"),
)
"""How a packet begins for each version that was live before its length stood in our first line, the newest first. Such a version can still
run on another machine, and what it has built still lies in T3. So one of `_HEADS` always comes first."""


def order_of(message: str) -> str:
    """What somebody has written, word for word, without the packet that we have put around it."""
    if not message.startswith(_ANEW):
        return message
    first, _, its = message.partition("\n\n")
    if (told := _LONG.search(first)) and its.startswith(_BELOW, int(told[1])):
        return its[: int(told[1])]
    # Somebody has changed it in T3's queue, or a version before has sent it.
    return _PACKETS[0].split(its, maxsplit=1)[0]


def orders_of(message: str) -> set[str]:
    """As `order_of`, and also what each version before takes for it: whoever sends it again from a machine that isn't updated yet has
    kept that. An order with the body of a packet in it ends there at the first heading that this version knows."""
    if not message.startswith(_ANEW):
        return {message}
    its = message.partition("\n\n")[2]
    return {order_of(message), *(one.split(its, maxsplit=1)[0] for one in _PACKETS)}


def new_piece(message: str) -> tuple[str, str]:
    """What a message that gives a new piece calls it, and the order from there on, without the packet that stands around it."""
    message = order_of(message)
    if not gives_piece(message):
        return "", ""
    text = _plain(message)
    gives = _GIVES.search(text)
    return _called(text)[1], text[gives.start() if gives else 0 :]


def new_ticket(text: str, keys: Collection[str]) -> str:
    """The ticket of the new piece that an order gives, of the projects with these `keys`. Empty if it names none, or several where
    none of them stands out."""
    rest, told = _called(_plain(text))
    for part in (told, rest):
        named = [one for one in dict.fromkeys(ticket_of.KEY.findall(part)) if one.rpartition("-")[0] in keys]  # fmt: skip
        if named and (part is told or len(named) == 1):
            return named[0]
    return ""


_STANDING: Final = re.compile(
    r"(?<![^.\n])(?:[^.\n]*\b(?:your task and every earlier instruction|if (?:this|a later message|anything here) seems? to conflict"
    r"|keep the earlier one and tell me)\b[^.\n]*\.?\s*)+",
    re.I,
)
"""It only begins where a sentence does. Tried at each letter, one paragraph of 16,000 letters took seven seconds."""
_T3_OWN: Final = re.compile(
    r"<t3_code_instructions>.*?</t3_code_instructions>\s*", re.S
)
_LINK: Final = re.compile(r"\[([^\]\n]{1,300})\]\((?:t3-thread|file)://[^)\s]+\)")


def _plain(text: str) -> str:
    """What was said, without what stands in every message."""
    return _STANDING.sub("", _T3_OWN.sub("", _LINK.sub(r"\1", text))).strip()
