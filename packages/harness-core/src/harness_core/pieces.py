"""What was found goes into the list of the ticket where it belongs, instead of into a ticket of its own.

Colophon has the record. Nothing is kept here, and nothing goes there by itself: somebody chooses the ticket."""

import json
import math
import re
import uuid
from collections import Counter, defaultdict
from collections.abc import Collection, Sequence
from typing import Any, Final, NamedTuple

from harness_core import colophon_tickets
from harness_core.errors import HarnessError

type Row = dict[str, Any]

_WORD: Final = re.compile(r"[a-z]{3,}|\d{2,}")
_COMMON: Final = frozenset(
    "the and for with that this not are its from has have but than then one can when only each which they their them there"
    " was were will what who any all does into".split()
)
_ITEM: Final = re.compile(r"(?:[-*+]|\d+[.)])\s+")
_HEAD: Final = re.compile(r"#{2,6}\s+")
_SENTENCE: Final = re.compile(r".{25,}?[.?!](?=\s|$)")
_WEIGHT: Final = re.compile(r"(?<!\d )\b(?:CRITICAL|HIGH|MEDIUM|LOW)\b")


class No(HarnessError):
    """Why nothing comes of it, in a sentence for whoever ran the command."""

    def __init__(self, code: str, said: str) -> None:
        super().__init__(code)
        self.said = said


class Piece(NamedTuple):
    key: str
    title: str
    subject: str
    lines: list[str]


def _pages(*words: str, of: str) -> tuple[list[Row], Row]:
    """All that these words ask for, and the last page of it."""
    found: list[Row] = []
    more: list[str] = []
    while True:
        # harness: allow-loop-io one page after the other, as Colophon hands them out
        page = colophon_tickets.call([*words, *more, "--limit", "200"])
        found += page[of]
        if not page["next"]:
            return found, page
        more = ["--cursor", page["next"]]


def subjects(project: str) -> set[str]:
    """The types that have other tickets below them."""
    return {kind.id for kind in colophon_tickets.project_requirements(project).types if kind.level > 0}  # fmt: skip


def opened(project: str) -> list[Piece]:
    """The open tickets of a project with their open lines, without the subjects."""
    asked = f"project = {project} AND statusCategory != done"
    rows = colophon_tickets.call(["issue", "list", asked, "--all", "--limit", "200", "--json"], timeout=90)  # fmt: skip
    above = subjects(project)
    name = {row["key"]: row["summary"] for row in rows if row["type"] in above}
    lines: defaultdict[str, list[str]] = defaultdict(list)
    for line in _pages("delivery", "todos", "--project", project, of="todos")[0]:
        lines[line["key"]].append(line["title"])
    return [Piece(row["key"], row["summary"], name.get(row["parent"], ""), lines[row["key"]]) for row in rows if row["type"] not in above]  # fmt: skip


def findings(text: str) -> tuple[list[str], list[str]]:
    """What a file says, one by one: each entry of a list, or each heading with a weight such as HIGH and all below it. If some
    have a weight, only they are findings. Without any entry it is each paragraph. What is left out comes back apart."""
    found, around, now = list[list[str]](), list[list[str]](), list[str]()
    whole = gap = False
    for line in text.splitlines():
        if (head := _HEAD.match(line)) or (not whole and _ITEM.match(line)):
            now = [(_HEAD if head else _ITEM).sub("", line, count=1)]
            # One with two weights, or with nothing else, only stands above others.
            whole = bool(head) and len(now[0]) > 15 and len(_WEIGHT.findall(now[0])) == 1  # fmt: skip
            (around if head and not whole else found).append(now)
        elif not line.strip(" -*_=|"):
            gap = True
            continue
        elif now and (whole or not gap or line[0].isspace()):
            now.append(line)
        else:
            around.append(now := [line])
        gap = False
    if heavy := [one for one in found if _WEIGHT.search(one[0][:80])]:
        found, around = heavy, [*around, *(one for one in found if one not in heavy)]
    flat = [[" ".join(" ".join(one).split()) for one in some] for some in (found, around)]  # fmt: skip
    return (flat[0], flat[1]) if found else (flat[1], [])


def _words(text: str) -> Counter[str]:
    return Counter(w for w in _WORD.findall(text.lower()) if w not in _COMMON)


def suggest(text: str, pieces: Collection[Piece]) -> list[tuple[Piece, list[str]]]:
    """The tickets that are most like a text, and the words that say so.

    A ticket is what stands in it: its name and its lines, each by itself, so a long list doesn't win by its length. The three
    lines that are most alike count most. On 506 real tickets the right one was among the first eight for 84%, and for 75%
    where they had no names yet."""
    has = {piece.key: [*map(_words, (f"{piece.title} {piece.subject}", *piece.lines))] for piece in pieces}  # fmt: skip
    often = Counter(word for texts in has.values() for one in texts for word in one)
    total = sum(map(len, has.values())) + 1

    def weighed(words: Counter[str]) -> dict[str, float]:
        its = {word: (1 + math.log(n)) * math.log(total / often[word]) for word, n in words.items() if often[word]}  # fmt: skip
        size = math.hypot(*its.values()) or 1
        return {word: weight / size for word, weight in its.items()}

    asked = weighed(_words(text))
    ranked: list[tuple[float, Piece, list[str]]] = []
    for piece in pieces:
        why: Counter[str] = Counter()
        alike: list[float] = []
        for one in has[piece.key]:
            shared = {word: weight * asked.get(word, 0) for word, weight in weighed(one).items()}  # fmt: skip
            why.update(shared)
            alike.append(sum(shared.values()))
        score = 0.2 * sum(sorted(alike)[-3:]) + 0.4 * sum(alike) / len(alike)
        if score > 0:
            ranked.append((score, piece, [word for word, _ in why.most_common(4) if why[word]]))  # fmt: skip
    ranked.sort(key=lambda one: -one[0])
    return [(piece, why) for _, piece, why in ranked[:8]]


def line(key: str, text: str, was: str = "") -> Row:
    """A finding as a line of a ticket. The same words in the same ticket are the same line, whoever says them again."""
    end = f" · {was}" if was else ""
    first = found[0] if (found := _SENTENCE.match(text)) else text
    if len(first) + len(end) > 255:
        first = first[: 254 - len(end)].rsplit(" ", 1)[0] + "…"
    return {"id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"harness\n{key}\n{text}")), "kind": "todo", "title": first + end} | ({"note": text} if first != text else {})  # fmt: skip


def put(key: str, lines: Sequence[Row]) -> tuple[list[Row], list[Row]]:
    """Write these lines into the list of a ticket with one call: those that are new, and those that were there already."""
    for _ in range(3):
        # harness: allow-loop-io again only if somebody has changed the ticket in between
        items, page = _pages("work", "list", key, of="items")
        there = {item["id"]: item for item in items}
        new = {one["id"]: one for one in lines if one["id"] not in there}
        write = ["work", "update", key, "--if-version", str(page["issue_version"]), "--file", "-"]  # fmt: skip
        try:
            if new:
                colophon_tickets.call(write, stdin=json.dumps([*new.values()]))
        except colophon_tickets.TicketCallError:
            if _pages("work", "list", key, of="items")[1]["issue_version"] == page["issue_version"]:  # fmt: skip
                raise
            continue
        return [*new.values()], [there[one["id"]] for one in lines if one["id"] in there]  # fmt: skip
    raise No("piece_busy", f"Somebody else keeps changing {key}. Run it again.")


def fold(row: Row, into: str) -> None:
    """Close a ticket that is a line of another one now."""
    steps = [step["name"] for step in row["transitions"] if step.get("outcome") == "cancelled"]  # fmt: skip
    if not steps:
        raise No("piece_no_step", f"{row['key']} can't be closed from where it stands. Close it by hand.")  # fmt: skip
    colophon_tickets.call(["issue", "move", row["key"], steps[0], "--if-version", str(row["version"]), "--comment", f"It is a line of {into} now.", "--json"])  # fmt: skip
