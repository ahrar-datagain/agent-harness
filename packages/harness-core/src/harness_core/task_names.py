"""One short name for each task on a desk, in the graph and in a worker's instructions."""

import re
from collections import Counter
from collections.abc import Iterable
from typing import Final

from harness_core import desk, threads
from harness_core.threads import Address

_NAME: Final = 60
_KEYED: Final = re.compile(rf"^{threads.TICKET.pattern}(?:\s*[·:,]\s*|\s+)")
_BRACKET: Final = re.compile(r"\s*\([^()]*(?:\)|$)\s*$")
_MODEL: Final = re.compile(
    r"^(?:(?:codex|claude|gemini|gpt|opus|sonnet|haiku|astra|sol|fable|neon)\b"
    r"(?=$|[- ](?:\d|astra|sol|opus|sonnet|haiku|fable|neon|gpt|low|medium|high|xhigh|max|because))|because\b)",
    re.I,
)
_ADDRESS: Final = re.compile(
    r"\b(?:t3-thread://|https://app\.t3\.codes/threads/|(?:mcp|thread|node):)\S+"
    r"|\b[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}\b",
    re.I,
)


def plain(unit: str) -> str:
    """An explicit unit keeps its name. Drop its ticket if there is a name after it."""
    name = _BRACKET.sub("", _ADDRESS.sub("", unit).strip())
    return threads.one_line(_KEYED.sub("", name) or name, _NAME)


def does(title: str) -> str:
    """The first description after the heading, skipping tickets and model choices."""
    heading, *parts = title.split("·")
    if threads.TICKET.fullmatch(desk.unit_of(heading)):
        parts.insert(0, _KEYED.sub("", heading))
    for part in parts:
        text = _BRACKET.sub("", _ADDRESS.sub("", part).strip())
        if text and not _MODEL.match(text) and not threads.TICKET.fullmatch(text):
            return threads.one_line(text)
    return ""


def names(world: desk.World, addresses: Iterable[Address]) -> dict[Address, str]:
    """Use the task after a shared heading or a ticket, even when it begins in lower case. Viewers see the name too, so equal
    ones are numbered in a fixed order that gives away no machine or address. A real name such as "Build 2" isn't given a second
    time."""
    titles = {who: world.titles.get(who, ("", 0.0))[0] for who in addresses}
    found = {
        who: plain(desk.unit_of(_ADDRESS.sub("", title).partition("·")[0]))
        for who, title in titles.items()
    }
    first = Counter(name.casefold() for name in found.values())
    for who, name in found.items():
        if _MODEL.match(name):
            name = ""
        if not name or first[name.casefold()] > 1 or threads.TICKET.fullmatch(name):
            if more := plain(does(titles[who])):
                name = threads.one_line(more[0].upper() + more[1:], _NAME)
        found[who] = name or "Task"

    counts = Counter(name.casefold() for name in found.values())
    used = set(counts)
    numbers: Counter[str] = Counter()
    for who in sorted(
        who for who, name in found.items() if counts[name.casefold()] > 1
    ):
        label = found[who]
        key = label.casefold()
        while label.casefold() in used:
            numbers[key] += 1
            end = f" {numbers[key]}"
            label = threads.one_line(found[who], _NAME - len(end)) + end
        used.add(label.casefold())
        found[who] = label
    return found
