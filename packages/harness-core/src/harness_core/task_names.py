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
_PART: Final = re.compile(r"\(((?:\d{1,2}/)?\w{1,2})\)\s*$")
_ADDRESS: Final = re.compile(
    r"\b(?:t3-thread://|https://app\.t3\.codes/threads/|(?:mcp|thread|node):)\S+"
    r"|\b[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}\b",
    re.I,
)


def plain(unit: str) -> str:
    name = _BRACKET.sub("", _ADDRESS.sub("", unit).strip())
    return threads.one_line(_KEYED.sub("", name) or name, _NAME)


def leads(title: str) -> bool:
    return re.match(r"(?:CAPTAIN|LEAD)\b", title, re.I) is not None


def does(title: str) -> str:
    heading, *parts = title.split("·")
    role = heading.strip().casefold()
    if role in desk.ROLES and parts:
        heading = desk.heading(title)
        first = parts[0].strip()
        parts = [part for part in parts if part.strip() != heading]
        if role in ("writer", "reviewer") and not heading.isupper() and first == heading:
            parts.insert(0, heading)
    if not heading.isupper() and threads.TICKET.fullmatch(desk.unit_of(heading)):
        parts.insert(0, _KEYED.sub("", heading))
    for part in parts:
        text = _BRACKET.sub("", _ADDRESS.sub("", part).strip())
        if re.fullmatch(r"round \d+", text):
            break
        if text and not text.isupper() and not _MODEL.match(text):
            return threads.one_line(text)
    return ""


def names(world: desk.World, addresses: Iterable[Address]) -> dict[Address, str]:
    titles = {who: world.titles.get(who, ("", 0.0))[0] for who in addresses}
    found = {who: plain(desk.unit_of(_ADDRESS.sub("", title))) for who, title in titles.items()}
    heads = found.copy()
    first = Counter(name.casefold() for name in found.values())
    for who, name in found.items():
        if name and leads(titles[who]):
            continue
        if _MODEL.match(name):
            name = ""
        if not name or first[name.casefold()] > 1 or threads.TICKET.fullmatch(name):
            if more := plain(does(titles[who])):
                name = threads.one_line(more[0].upper() + more[1:], _NAME)
        found[who] = name or "Task"

    counts = Counter(name.casefold() for name in found.values())
    apart: dict[Address, str] = {}
    for who, name in found.items():
        part = _PART.search(desk.unit_of(titles[who]))
        beside = part[1] if part else threads.one_line(heads[who], 20)
        if counts[name.casefold()] > 1 and beside.casefold() not in ("", name.casefold()):
            apart[who] = f"{threads.one_line(name, _NAME - len(beside) - 3)} ({beside})"
    once = Counter(name.casefold() for name in apart.values())
    found |= {who: name for who, name in apart.items() if once[name.casefold()] == 1}
    counts = Counter(name.casefold() for name in found.values())
    used = set(counts)
    numbers: Counter[str] = Counter()
    for who in sorted(who for who, name in found.items() if counts[name.casefold()] > 1):
        label = found[who]
        key = label.casefold()
        while label.casefold() in used:
            numbers[key] += 1
            end = f" {numbers[key]}"
            label = threads.one_line(found[who], _NAME - len(end)) + end
        used.add(label.casefold())
        found[who] = label
    return found
