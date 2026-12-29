"""What was found goes into the list of the ticket where it belongs, instead of into a ticket of its own.

Colophon has the record. Nothing is kept here, and nothing goes there by itself: somebody chooses the ticket."""

import json
import math
import re
import uuid
from collections import Counter, defaultdict
from collections.abc import Callable, Sequence
from itertools import takewhile
from typing import Any, Final, NamedTuple, cast

from harness_core import colophon_tickets
from harness_core.errors import HarnessError

type Row = dict[str, Any]

_WORD: Final = re.compile(r"[a-z]{3,}|\d{2,}")
_COMMON: Final = frozenset(
    "the and for with that this not are its from has have but than then one can when only each which they their them there"
    " was were will what who any all does into".split()
)
# A line of a file: a heading, an entry of a list, or the beginning of a block of code.
_HEAD: Final = re.compile(r"(#{1,6})\s+")
_ITEM: Final = re.compile(r"(\s*)(?:[-*+]|\d+[.)])\s+")
_CODE: Final = re.compile(r"\s*(?:(?:[-*+]|\d+[.)])\s+)?(```+|~~~+)[^`]*$")
_SENTENCE: Final = re.compile(r".{25,}?[.?!](?=\s|$)")
_W: Final = "(?:CRITICAL|HIGH|MEDIUM|LOW)"
_WEIGHT: Final = re.compile(rf"\b{_W}\b")
# The two forms of a finding, this and `_LISTED`. Of a weight elsewhere nobody knows what it means.
_HEADED: Final = re.compile(rf"(?:\d+[.)]?\s+)?{_W}(?:\s*[:—–]|\s+-)\s*\S")
_LISTED: Final = re.compile(rf"(?:\*\*|\[)?{_W}\b(?!-\w)\W*\w")
_NEAR: Final = re.compile(rf"(?!\s*\|)\W*(?:\*\*[^*]*?\b{_W}\b|(?:[A-Z][A-Z\d-]*\d\W+)?{_W}\b|(?i:{_W})\s*[:*\])]|(?i:severity|priority)\W+(?i:{_W})\b)")  # fmt: skip
# In the place of its weight, once it is repaired. It needs no line any more.
_GONE: Final = re.compile(r"(?:\*\*)?GONE\b")
FORM: Final = "A finding is `### HIGH: what is wrong` with all about it below, or `- LOW: what is wrong` in a list that isn't indented."  # fmt: skip
_ITSELF: Final = frozenset(
    "key project type summary description status status_category version rank parent reporter created_by created_at updated_at"
    " permissions conversations_enabled can_link_creator client_ref transitions".split()
)
"""What a ticket says of itself. All else would be lost with it, but `_ALONG` goes into its line."""
_ALONG: Final = ("priority", "labels", "components", "due", "due_at", "fields")
_TIMES: Final = ("estimate_s", "remaining_s", "spent_s")
_GIVEN: Final = frozenset("id kind state title origin position human_required proof_required owner_mode".split())  # fmt: skip
"""What an entry that its type has given to every ticket says of itself."""
_COUNTS: Final = frozenset("todo_count criterion_count proof_missing human_count missing_definition".split())  # fmt: skip
"""What Colophon says of its own counts."""
_REASON: Final = re.compile(r"Define at least one verifiable outcome in Definition of Done\.|(?:Finish|Verify|Provide evidence for) \d+ [a-z -]+\.")  # fmt: skip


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
    ids: Sequence[str] = ()


def known(said_: object, *needs: str) -> list[Row]:
    """These rows of an answer of Colophon, if they have what is needed. Whatever breaks after that is our own."""
    rows = cast(list[object], said_) if isinstance(said_, list) else [None]
    if any(not isinstance(one, dict) or not {*needs} <= cast(Row, one).keys() for one in rows):  # fmt: skip
        raise No("colophon_form", "Colophon has answered in a form that can't be read here.")  # fmt: skip
    return cast(list[Row], rows)


def _pages(*words: str, of: str) -> tuple[list[Row], int]:
    """All that these words ask for, and the version of the ticket at the first page. Whoever writes names that one, so if
    somebody has changed the ticket between two pages, Colophon refuses it, and all is read anew."""
    found: list[Row] = []
    seen: list[Row] = []
    while not seen or seen[-1]["next"]:
        more = ["--cursor", seen[-1]["next"]] if seen else []
        # harness: allow-loop-io one page after the other, as Colophon hands them out
        page = colophon_tickets.call([*words, *more, "--limit", "200"])
        seen += known([page], of, "next")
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
    lines: defaultdict[str, list[Row]] = defaultdict(list)
    for line in _pages("delivery", "todos", "--project", project, of="todos")[0]:
        lines[line["key"]].append(line)
    return [Piece(row["key"], row["summary"], name.get(row["parent"], ""), [one["title"] for one in lines[row["key"]]], [one["id"] for one in lines[row["key"]]]) for row in rows if row["type"] not in above]  # fmt: skip


def _coded(text: str) -> tuple[list[tuple[int, str, str]], int]:
    """Each line with its number, and whether it begins a block of code or stands in one. Then where one begins that never ends."""
    rows: list[tuple[int, str, str]] = []
    code, since = "", 0
    for at, line in enumerate(text.expandtabs(4).splitlines(), 1):
        mark = _CODE.match(line)
        rows.append((at, line, "in" if code else "begins" if mark else ""))
        if code:
            code = "" if mark and mark[1].startswith(code) and not line.strip(" `~") else code  # fmt: skip
        elif mark:
            code, since = mark[1], at
    return rows, since if code else 0


def prose(text: str) -> str:
    """Leave out quoted examples and fenced or indented code before looking for instructions to act on."""
    return "\n".join(
        line
        for _, line, code in _coded(text)[0]
        if not code
        and not line.startswith("    ")
        and not line.lstrip().startswith(">")
    )


def below(text: str, name: str) -> str:
    """What stands under the headings with this name, for `findings`. A finding on the same level ends none of them."""
    rows: list[str] = []
    level = 0
    for _, line, code in _coded(text)[0]:
        if not code and (head := _HEAD.match(line)):
            title = line[head.end() :]
            if re.match(rf"\W*{name}\b", title, re.I):
                level = len(head[1])
                continue
            if len(head[1]) <= level and not _NEAR.match(title):
                level = 0
        if level:
            rows.append(line)
    return "\n".join(rows)


def findings(text: str) -> tuple[list[str], list[str], list[tuple[int, str, str]]]:
    """What a file says, one by one, what is left out of it, and each line of which nobody knows for certain what is meant,
    with its number and the reason.

    Two forms count: a heading that begins with its weight, with all below it up to the next one of the same or a higher level,
    and an entry of a list that isn't indented and begins with its weight. `over` is the level of the heading whose finding we
    are in, `entry` whether we are in an entry, and `plain` has the entries of this list without a weight. What stands below one
    that is repaired is no part of it."""
    parts: list[tuple[int, int, str, list[str]]] = []
    gap = True
    lines_, since = _coded(text)
    for at, line, code in lines_:
        inside = code == "in"
        if not code and not line.strip(" -*_="):
            gap = True
            continue
        if not inside and (head := _HEAD.match(line)):
            parts.append((at, len(head[1]), "head", [line[head.end() :]]))
        elif not inside and (item := _ITEM.match(line)):
            parts.append((at, 7 + len(item[1]), "item", [line[item.end() :]]))
        elif parts and (not gap or line[:1] in ("", " ")) and (inside or not _NEAR.match(line)):  # fmt: skip
            parts[-1][3].append(line)
        else:
            parts.append((at, 7, "text", [line]))
        gap = False
    wrong = [(since, "```", "begins a block of code that never ends")] if since else []
    found, rest = list[list[str]](), list[list[str]]()
    over, entry, listed, plain = 0, False, False, list[tuple[int, str, str]]()
    shut = False
    for n, (at, depth, kind, lines) in enumerate(parts):
        first, head = lines[0].strip(), kind == "head"
        entry, gone = entry and depth > 7, (kind, depth) == ("item", 7) and _GONE.match(first)  # fmt: skip
        if head:
            over, listed, plain = over if depth > over else 0, False, []
        heavy = _NEAR.match(first) or (head and _WEIGHT.search(first))
        below = takewhile(lambda one: one[2] != "head" or one[1] > depth, parts[n + 1 :])  # fmt: skip
        if heavy and head and (under := sum(one[1:3] == (depth + 1, "head") for one in below)):  # fmt: skip
            wrong.append((at, first, f"has {under} heading{'s' * (under > 1)} under it. Write each one as `### HIGH: what is wrong`"))  # fmt: skip
        elif heavy and over:
            wrong.append((at, first, "has a weight of its own inside another finding"))
        elif heavy and head and _HEADED.match(first):
            over = depth
            found.append([])
        elif heavy and (kind, depth) == ("item", 7) and _LISTED.match(first):
            entry = listed = True
            found.append([])
        elif heavy:
            wrong.append((at, first, "has a weight, but isn't written as a finding"))
        elif (kind, depth, over) == ("item", 7, 0) and not gone:
            plain.append((at, first, "has no weight, and others in its list have one"))
        if listed:
            wrong, plain = [*wrong, *plain], []
        if over or entry:
            found[-1] += lines
        elif head or gone or shut or not rest or _WEIGHT.search(" ".join(lines)):
            shut = bool(gone)
            rest.append([*lines])
        else:
            rest[-1] += lines
    flat = [[" ".join(" ".join(one).split()) for one in some] for some in (found, rest)]
    return flat[0], flat[1], sorted(wrong)


def words(text: str) -> Counter[str]:
    """The words of a text that say what it is about, and how often each stands there."""
    return Counter(w for w in _WORD.findall(text.lower()) if w not in _COMMON)


def index(pieces: Sequence[Piece]) -> Callable[[str], list[tuple[Piece, list[str]]]]:
    """Which tickets are most like a text, and the words that say so. What they have is read once for all texts.

    A ticket is what stands in it: its name and its lines, each by itself, so a long list doesn't win by its length. The three
    lines that are most alike count most. On 506 real tickets the right one was among the first eight for 84%, and for 75%
    where they had no names yet."""
    has = [(n, words(one)) for n, piece in enumerate(pieces) for one in (f"{piece.title} {piece.subject}", *piece.lines)]  # fmt: skip
    often = Counter(word for _, words in has for word in words)

    def weighed(words: Counter[str]) -> dict[str, float]:
        its = {word: (1 + math.log(n)) * math.log((len(has) + 1) / often[word]) for word, n in words.items() if often[word]}  # fmt: skip
        size = math.hypot(*its.values()) or 1
        return {word: weight / size for word, weight in its.items()}

    where: defaultdict[str, list[tuple[int, int, float]]] = defaultdict(list)
    for at, (n, its) in enumerate(has):
        for word, weight in weighed(its).items():
            where[word].append((n, at, weight))

    def suggest(text: str) -> list[tuple[Piece, list[str]]]:
        alike, why = defaultdict[int, Any](Counter), defaultdict[int, Any](Counter)
        for word, asked in weighed(words(text)).items():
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


# `False` and 0 are none of these: somebody may have meant them.
_NOTHING: Final[tuple[Any, ...]] = (None, "", [], {})


def _said(value: Any) -> Any:
    return {k: v for k, v in cast(Row, value).items() if v is not None} if isinstance(value, dict) else value  # fmt: skip


def _own_list(row: Row) -> list[str]:
    """What stands in the list of a ticket that its type hasn't given to every ticket."""
    work = cast(Row, _said(row.get("work")) or {})
    if not {"todo_count", "criterion_count", "blocked_reasons"} <= work.keys():
        return ["work"]
    found = [f"work.{name}" for name, value in work.items() if name not in (*_COUNTS, "blocked_reasons") and value != 0]  # fmt: skip
    if not all(_REASON.fullmatch(str(one)) for one in work["blocked_reasons"]):
        found.append("work.blocked_reasons")
    # harness: allow-loop-io one read, and only for a ticket that has a list
    items = _pages("work", "list", row["key"], of="items")[0] if work["todo_count"] or work["criterion_count"] else []  # fmt: skip
    for item in items:
        given = item["state"] == "open" and str(item.get("origin")).startswith("type:") and item.get("owner_mode") in (None, "unassigned")  # fmt: skip
        found += [f"{name} in its list" for name, value in item.items() if name not in _GIVEN and value not in _NOTHING] or ([] if given else ["a list of its own"])  # fmt: skip
    return [*dict.fromkeys(found)]


def more(row: Row) -> list[str]:
    """What a ticket holds beyond its text, by name. Whatever isn't known for certain counts, and so does what is missing.
    Whoever has opened it is told of it, always, and stands wherever a person is named, so that alone counts for nothing."""
    who = {"person": cast(Row, row.get("reporter") or {}).get("person")}
    none: Row = {"items": [], "total": 0}
    empty: dict[str, list[Any]] = {
        **{"comments": [none], "links": [none], "evidence": [[]]},
        "watchers": [none, {"items": [who], "total": 1}],
        "context_summary": [{"artifact_count": 0, "artifacts_visible": True}],
    }
    found = [name for name, fits in empty.items() if _said(row.get(name)) not in fits]
    if row["status_category"] != "todo":
        found.append("work that has begun")
    if not _ways(row):
        found.append("no step that closes it")
    people = (("assignee", "reporter"), ("current_worker", "created_by"))
    for name, first in people:
        its, known = cast(Row, row.get(name) or {}), cast(Row, row.get(first) or {})
        found += [name] if any(v != known.get(k) for k, v in its.items()) else []
    known_ = {*_ITSELF, *_ALONG, *empty, "work", *(name for name, _ in people)}
    found += [name for name, value in row.items() if name not in known_ and value not in _NOTHING and not (name in _TIMES and value == 0)]  # fmt: skip
    return [*found, *_own_list(row)]


def told(row: Row) -> str:
    """All that a ticket says, if there is nothing more in it."""
    along = [f"{name}: {json.dumps(row[name], ensure_ascii=False)}" for name in _ALONG if row.get(name)]  # fmt: skip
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
    return {"id": str(id_), "kind": "todo", "title": first + end} | ({"note": text} if row or text != first else {})  # fmt: skip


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
    """Close a ticket that is a line of another one now. If it is closed already, another agent may have done the same, or
    something else."""
    why = f"It is a line of {into} now."
    try:
        colophon_tickets.call(["issue", "move", row["key"], _ways(row)[0], "--if-version", str(row["version"]), "--comment", why, "--json"])  # fmt: skip
    except colophon_tickets.TicketCallError:
        now = colophon_tickets.call(["issue", "view", row["key"], "--json"])
        if now["status_category"] != "done":
            raise
        if why not in [one.get("body") for one in now["comments"]["items"]]:
            raise No("piece_closed", f"Somebody else has closed {row['key']} meanwhile. Its line stands in {into}: look whether it still belongs there.") from None  # fmt: skip
    return []
