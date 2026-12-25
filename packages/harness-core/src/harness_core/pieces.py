"""What was found goes into the list of the ticket where it belongs, instead of into a ticket of its own.

Colophon has the record. Nothing is kept here, and nothing goes there by itself: somebody chooses the ticket."""

import json
import math
import re
import uuid
from collections import Counter, defaultdict
from collections.abc import Callable, Sequence
from typing import Any, Final, NamedTuple, cast

from harness_core import colophon_tickets
from harness_core.errors import HarnessError

type Row = dict[str, Any]

_WORD: Final = re.compile(r"[a-z]{3,}|\d{2,}")
_COMMON: Final = frozenset(
    "the and for with that this not are its from has have but than then one can when only each which they their them there"
    " was were will what who any all does into".split()
)
# A line of a file: a heading, an entry of a list, or a table.
_HEAD: Final = re.compile(r"(#{1,6})\s+")
_ITEM: Final = re.compile(r"(\s*)(?:[-*+]|\d+[.)])\s+")
_CODE: Final = re.compile(r"\s*(?:(?:[-*+]|\d+[.)])\s+)?(```+|~~~+)[^`]*$")
_SENTENCE: Final = re.compile(r".{25,}?[.?!](?=\s|$)")
# Behind a number of its own it is a count: "0 CRITICAL, 12 HIGH".
_WEIGHT: Final = re.compile(
    r"(?<![\s(*]\d )(?<![\s(*]\d\d )\b(?:CRITICAL|HIGH|MEDIUM|LOW)\b"
)
_NAMED: Final = r"(?:[Ss]everity|[Ww]eight|[Pp]riority)\W+"
# In an entry it stands at the beginning, after a number or such a name at most, or in what is printed bold there.
_FIRST: Final = re.compile(
    rf"(?:\*\*[^*]*?|\W*(?:[A-Z][A-Z\d-]*\d\W+|{_NAMED})?){_WEIGHT.pattern}"
)
_LABEL: Final = re.compile(rf"\W*{_NAMED}{_WEIGHT.pattern}")
# What a ticket says of itself, and what goes into the note of its line. Whatever else it has would be lost with it.
_ITSELF: Final = frozenset(
    "key project type summary description status status_category version rank parent reporter created_by created_at updated_at"
    " permissions conversations_enabled can_link_creator client_ref watchers transitions due_at".split()
)
_ALONG: Final = ("priority", "labels", "components", "due", "fields")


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


def _pages(*words: str, of: str) -> tuple[list[Row], int]:
    """All that these words ask for, and the version of the ticket at the first page. Whoever writes names that one, so if
    somebody has changed the ticket between two pages, Colophon refuses it, and all is read anew."""
    found: list[Row] = []
    seen: list[Row] = []
    while not seen or seen[-1]["next"]:
        more = ["--cursor", seen[-1]["next"]] if seen else []
        # harness: allow-loop-io one page after the other, as Colophon hands them out
        seen.append(colophon_tickets.call([*words, *more, "--limit", "200"]))
        found += seen[-1][of]
        if len({page["next"] for page in seen}) < len(seen):
            raise No("piece_pages", "Colophon hands out the same page again and again.")
    return found, seen[0].get("issue_version", 0)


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
    """What a file says, one by one, and what is left out of it.

    Each line is read by three facts: inside a block of code or not, the level of its heading, and the depth of its list. A
    finding is a heading or an entry with its weight, such as HIGH, and all below it until the next one of the same or a higher
    level. A heading that is nothing but a weight gives it to what stands directly below. Without any weight each entry of a
    list is one, or each paragraph. Tables are none."""
    parts: list[tuple[int, str, list[str]]] = []
    code, opened_at, gap = "", 0, True
    for at, line in enumerate(text.expandtabs(4).splitlines(), 1):
        inside, mark = bool(code), _CODE.match(line)
        if inside:
            code = "" if mark and mark[1].startswith(code) and not line.strip(" `~") else code  # fmt: skip
        elif mark:
            code, opened_at = mark[1], at
        elif not line.strip(" -*_="):
            gap = True
            continue
        if not inside and (head := _HEAD.match(line)):
            parts.append((len(head[1]), "head", [line[head.end() :]]))
        elif not inside and (item := _ITEM.match(line)):
            parts.append((7 + len(item[1]), "item", [line[item.end() :]]))
        elif parts and (not gap or line[:1] in ("", " ")):
            parts[-1][2].append(line)
        else:
            parts.append((7, "table" if line[0] == "|" else "text", [line]))
        gap = False
    starts = _starts(parts)
    above: list[int] = []
    found = {n: list[str]() for n in starts}
    rest: list[list[str]] = []
    for n, (depth, kind, lines) in enumerate(parts):
        while above and parts[above[-1]][0] >= depth:
            above.pop()
        if n in found:
            above.append(n)
        if above:
            found[above[-1]] += lines
        elif kind == "head" or not rest or _WEIGHT.search(" ".join(lines)):
            rest.append([*lines])
        else:
            rest[-1] += lines
    if code:
        rest.append([f"The block of code in line {opened_at} never ends, so all below it belongs to it."])  # fmt: skip
    return [" ".join(" ".join(one).split()) for one in found.values()], [" ".join(" ".join(one).split()) for one in rest]  # fmt: skip


def _starts(parts: Sequence[tuple[int, str, list[str]]]) -> list[int]:
    """Where a finding begins."""
    found: list[int] = []
    above: list[int] = []
    # An entry that is a name and a weight, by what it stands below.
    labels: defaultdict[int, list[int]] = defaultdict(list)
    over = below = 0
    for n, (depth, kind, lines) in enumerate(parts):
        while above and parts[above[-1]][0] >= depth:
            above.pop()
        if kind == "item" and _LABEL.match(lines[0]):
            labels[above[-1] if above else n].append(n)
            continue
        above.append(n)
        if depth <= over:
            over = below = 0
        weights = {*_WEIGHT.findall(lines[0])}
        if kind == "head" and len(weights) == 1 and not re.sub(rf"{_WEIGHT.pattern}|[Ff]indings|\W|\d", "", lines[0]):  # fmt: skip
            over, below = depth, 0
            continue
        if over and kind in ("head", "item"):
            below = below or depth
        if (over and depth == below) or (len(weights) == 1 if kind == "head" else kind == "item" and _FIRST.match(lines[0])):  # fmt: skip
            # One that has nothing of its own only stands above the others.
            if found and found[-1] == n - 1 and parts[n - 1][0] < depth and len(parts[n - 1][2]) == 1:  # fmt: skip
                found.pop()
            found.append(n)
    # It gives its weight to what it stands below. If several stand there, each is one of its own.
    found += [n for one, its in labels.items() for n in ([one] if len(its) == 1 else its)]  # fmt: skip
    lists = [depth for depth, kind, _ in parts if kind == "item"]
    return sorted({*found}) or [n for n, (depth, kind, _) in enumerate(parts) if (kind == "item" and depth == min(lists) if lists else kind == "text")]  # fmt: skip


def _words(text: str) -> Counter[str]:
    return Counter(w for w in _WORD.findall(text.lower()) if w not in _COMMON)


def index(pieces: Sequence[Piece]) -> Callable[[str], list[tuple[Piece, list[str]]]]:
    """Which tickets are most like a text, and the words that say so. What they have is read once for all texts.

    A ticket is what stands in it: its name and its lines, each by itself, so a long list doesn't win by its length. The three
    lines that are most alike count most. On 506 real tickets the right one was among the first eight for 84%, and for 75%
    where they had no names yet."""
    has = [(n, _words(one)) for n, piece in enumerate(pieces) for one in (f"{piece.title} {piece.subject}", *piece.lines)]  # fmt: skip
    often = Counter(word for _, words in has for word in words)

    def weighed(words: Counter[str]) -> dict[str, float]:
        its = {word: (1 + math.log(n)) * math.log((len(has) + 1) / often[word]) for word, n in words.items() if often[word]}  # fmt: skip
        size = math.hypot(*its.values()) or 1
        return {word: weight / size for word, weight in its.items()}

    where: defaultdict[str, list[tuple[int, int, float]]] = defaultdict(list)
    for at, (n, words) in enumerate(has):
        for word, weight in weighed(words).items():
            where[word].append((n, at, weight))

    def suggest(text: str) -> list[tuple[Piece, list[str]]]:
        alike, why = defaultdict[int, Any](Counter), defaultdict[int, Any](Counter)
        for word, asked in weighed(_words(text)).items():
            for n, at, weight in where[word]:
                alike[n][at] += asked * weight
                why[n][word] += asked * weight
        score = {n: 0.2 * sum(sorted(its.values())[-3:]) + 0.4 * its.total() / (1 + len(pieces[n].lines)) for n, its in alike.items()}  # fmt: skip
        best = sorted(score, key=lambda n: (-score[n], n))[:8]
        return [(pieces[n], [word for word, _ in why[n].most_common(4)]) for n in best if score[n] > 0]  # fmt: skip

    return suggest


def _ways(row: Row) -> list[str]:
    """The steps that close a ticket without calling it done."""
    return [step["name"] for step in row["transitions"] if step.get("outcome") == "cancelled" and not step.get("person_only")]  # fmt: skip


def _empty(value: Any) -> bool:
    if isinstance(value, dict):
        return all(map(_empty, cast(Row, value).values()))
    return value in (None, "", 0) or value == []


def more(row: Row) -> list[str]:
    """What a ticket holds beyond its text, by name. It is empty only if all of the ticket could be read, and is known."""
    left = {name: value for name, value in row.items() if name not in (*_ITSELF, *_ALONG)}  # fmt: skip
    found = [name for name in ("comments", "links", "evidence", "work", "context_summary") if row.get(name) is None]  # fmt: skip
    if row["status_category"] != "todo":
        found.append("work that has begun")
    if not _ways(row):
        found.append("no step that closes it")
    # Everybody who is named is whoever has opened it.
    for name, first in (("assignee", "reporter"), ("current_worker", "created_by")):
        its, known = cast(Row, row.get(name) or {}), cast(Row, row.get(first) or {})
        left[name] = {k: v for k, v in its.items() if v != known.get(k)}
    if shown := left.get("context_summary"):
        left["context_summary"] = {**shown, "artifacts_visible": shown.get("artifacts_visible") is not True}  # fmt: skip
    if work := left.pop("work", None):
        if work["todo_count"] or work["criterion_count"]:
            # What its type gives to every ticket says nothing about this one.
            items = _pages("work", "list", row["key"], of="items")[0]
            found += ["a list of its own"] if [one for one in items if one["state"] != "open" or not str(one.get("origin")).startswith("type:")] else []  # fmt: skip
    return [*found, *(name for name, value in left.items() if not _empty(value))]


def told(row: Row) -> str:
    """All that a ticket says, if there is nothing more in it."""
    along = [f"{name}: {json.dumps(row[name], ensure_ascii=False)}" for name in _ALONG if not _empty(row.get(name))]  # fmt: skip
    return " ".join(" ".join((f"{row['summary']}.", row.get("description") or "", *along)).split())  # fmt: skip


def line(key: str, text: str, row: Row | None = None) -> Row:
    """A finding as a line of a ticket. The same words in the same ticket are the same line, whoever says them again, and so is
    the same ticket that becomes one."""
    end = f" · {row['key']}" if row else ""
    first = found[0] if (found := _SENTENCE.match(text)) else text
    first = " ".join(row["summary"].split()) if row else first
    if len(first) + len(end) > 255:
        first = first[: 254 - len(end)].rsplit(" ", 1)[0] + "…"
    id_ = uuid.uuid5(uuid.NAMESPACE_URL, f"harness\n{key}\n{row['key'] if row else text}")  # fmt: skip
    return {"id": str(id_), "kind": "todo", "title": first + end} | ({"note": text} if text not in (first, f"{first}.") else {})  # fmt: skip


def put(key: str, lines: Sequence[Row], anew: bool) -> list[Row]:
    """Write these lines into the list of a ticket with one call, and say which were there already. `anew` also writes those
    again whose words have changed."""
    for _ in range(3):
        version = 0
        try:
            # harness: allow-loop-io again only if somebody has changed the ticket in between
            items, version = _pages("work", "list", key, of="items")
            there = {item["id"]: item for item in items}
            known = [one for one in lines if one["id"] in there and not (anew and any(there[one["id"]].get(k) != v for k, v in one.items()))]  # fmt: skip
            if new := {one["id"]: one for one in lines if one not in known}:
                colophon_tickets.call(["work", "update", key, "--if-version", str(version), "--file", "-"], stdin=json.dumps([*new.values()]))  # fmt: skip
            return [there[one["id"]] for one in known]
        except colophon_tickets.TicketCallError:
            if colophon_tickets.call(["work", "list", key, "--limit", "1"])["issue_version"] == version:  # fmt: skip
                raise
    raise No("piece_busy", f"Somebody else keeps changing {key}. Run it again.")


def fold(row: Row, into: str) -> list[str]:
    """Close a ticket that is a line of another one now."""
    try:
        colophon_tickets.call(["issue", "move", row["key"], _ways(row)[0], "--if-version", str(row["version"]), "--comment", f"It is a line of {into} now.", "--json"])  # fmt: skip
    except colophon_tickets.TicketCallError:
        # Another agent may have done the same.
        if colophon_tickets.call(["issue", "view", row["key"], "--json"])["status_category"] != "done":  # fmt: skip
            raise
    return []
