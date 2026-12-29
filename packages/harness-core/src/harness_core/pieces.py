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
_HEAD: Final = re.compile(r"(#{1,6})\s+")
_ITEM: Final = re.compile(r"(\s*)(?:[-*+]|\d+[.)])\s+")
_CODE: Final = re.compile(r"\s*(?:(?:[-*+]|\d+[.)])\s+)?(```+|~~~+)[^`]*$")
_SENTENCE: Final = re.compile(r".{25,}?[.?!](?=\s|$)")
_W: Final = "(?:CRITICAL|HIGH|MEDIUM|LOW)"
_WEIGHT: Final = re.compile(rf"\b{_W}\b")
_HEADED: Final = re.compile(rf"(?:\d+[.)]?\s+)?{_W}(?:\s*[:—–]|\s+-)\s*\S")
_LISTED: Final = re.compile(rf"(?:\*\*|\[)?{_W}\b(?!-\w)\W*\w")
_NEAR: Final = re.compile(rf"(?!\s*\|)\W*(?:\*\*[^*]*?\b{_W}\b|(?:[A-Z][A-Z\d-]*\d\W+)?{_W}\b|(?i:{_W})\s*[:*\])]|(?i:severity|priority)\W+(?i:{_W})\b)")  # fmt: skip
_GONE: Final = re.compile(r"(?:\*\*)?GONE\b")
FORM: Final = "A finding is `### HIGH: what is wrong` with all about it below, or `- LOW: what is wrong` in a list that isn't indented."  # fmt: skip
_ITSELF: Final = frozenset(
    "key project type summary description status status_category version rank parent reporter created_by created_at updated_at"
    " permissions conversations_enabled can_link_creator client_ref transitions".split()
)
_ALONG: Final = ("priority", "labels", "components", "due", "due_at", "fields")
_TIMES: Final = ("estimate_s", "remaining_s", "spent_s")
_GIVEN: Final = frozenset("id kind state title origin position human_required proof_required owner_mode".split())  # fmt: skip
_COUNTS: Final = frozenset("todo_count criterion_count proof_missing human_count missing_definition".split())  # fmt: skip
_REASON: Final = re.compile(r"Define at least one verifiable outcome in Definition of Done\.|(?:Finish|Verify|Provide evidence for) \d+ [a-z -]+\.")  # fmt: skip


class No(HarnessError):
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
    rows = cast(list[object], said_) if isinstance(said_, list) else [None]
    if any(not isinstance(one, dict) or not {*needs} <= cast(Row, one).keys() for one in rows):  # fmt: skip
        raise No("colophon_form", "Colophon has answered in a form that can't be read here.")  # fmt: skip
    return cast(list[Row], rows)


def _pages(*words: str, of: str) -> tuple[list[Row], int]:
    found: list[Row] = []
    seen: list[Row] = []
    while not seen or seen[-1]["next"]:
        more = ["--cursor", seen[-1]["next"]] if seen else []
        page = colophon_tickets.call([*words, *more, "--limit", "200"])
        seen += known([page], of, "next")
        found += seen[-1][of]
        if len({page["next"] for page in seen}) < len(seen):
            raise No("piece_pages", "Colophon hands out the same page again and again.")
    return found, seen[0].get("issue_version", 0)


def subjects(project: str) -> set[str]:
    return {kind.id for kind in colophon_tickets.project_requirements(project).types if kind.level > 0}  # fmt: skip


def opened(project: str) -> list[Piece]:
    asked = f"project = {project} AND statusCategory != done"
    rows = colophon_tickets.call(["issue", "list", asked, "--all", "--limit", "200", "--json"], timeout=90)  # fmt: skip
    above = subjects(project)
    name = {row["key"]: row["summary"] for row in rows if row["type"] in above}
    lines: defaultdict[str, list[Row]] = defaultdict(list)
    for line in _pages("delivery", "todos", "--project", project, of="todos")[0]:
        lines[line["key"]].append(line)
    return [Piece(row["key"], row["summary"], name.get(row["parent"], ""), [one["title"] for one in lines[row["key"]]], [one["id"] for one in lines[row["key"]]]) for row in rows if row["type"] not in above]  # fmt: skip


def _coded(text: str) -> tuple[list[tuple[int, str, str]], int]:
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
    return "\n".join(
        line
        for _, line, code in _coded(text)[0]
        if not code
        and not line.startswith("    ")
        and not line.lstrip().startswith(">")
    )


def below(text: str, name: str) -> str:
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
    return Counter(w for w in _WORD.findall(text.lower()) if w not in _COMMON)


def index(pieces: Sequence[Piece]) -> Callable[[str], list[tuple[Piece, list[str]]]]:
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
    return [step["name"] for step in row["transitions"] if step.get("outcome") == "cancelled" and not step.get("person_only")]  # fmt: skip


_NOTHING: Final[tuple[Any, ...]] = (None, "", [], {})


def _said(value: Any) -> Any:
    return {k: v for k, v in cast(Row, value).items() if v is not None} if isinstance(value, dict) else value  # fmt: skip


def _own_list(row: Row) -> list[str]:
    work = cast(Row, _said(row.get("work")) or {})
    if not {"todo_count", "criterion_count", "blocked_reasons"} <= work.keys():
        return ["work"]
    found = [f"work.{name}" for name, value in work.items() if name not in (*_COUNTS, "blocked_reasons") and value != 0]  # fmt: skip
    if not all(_REASON.fullmatch(str(one)) for one in work["blocked_reasons"]):
        found.append("work.blocked_reasons")
    items = _pages("work", "list", row["key"], of="items")[0] if work["todo_count"] or work["criterion_count"] else []  # fmt: skip
    for item in items:
        given = item["state"] == "open" and str(item.get("origin")).startswith("type:") and item.get("owner_mode") in (None, "unassigned")  # fmt: skip
        found += [f"{name} in its list" for name, value in item.items() if name not in _GIVEN and value not in _NOTHING] or ([] if given else ["a list of its own"])  # fmt: skip
    return [*dict.fromkeys(found)]


def more(row: Row) -> list[str]:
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
    along = [f"{name}: {json.dumps(row[name], ensure_ascii=False)}" for name in _ALONG if row.get(name)]  # fmt: skip
    return " ".join(" ".join((f"{row['summary']}.", row.get("description") or "", *along)).split())  # fmt: skip


def line(key: str, text: str, row: Row | None = None) -> Row:
    end = f" · {row['key']}" if row else ""
    first = found[0] if (found := _SENTENCE.match(text)) else text
    first = " ".join(row["summary"].split()) if row else first
    if len(first) + len(end) > 255:
        first = first[: 254 - len(end)].rsplit(" ", 1)[0] + "…"
    id_ = uuid.uuid5(uuid.NAMESPACE_URL, f"harness\n{key}\n{row['key'] if row else text}")  # fmt: skip
    return {"id": str(id_), "kind": "todo", "title": first + end} | ({"note": text} if row or text != first else {})  # fmt: skip


def put(key: str, lines: Sequence[Row], anew: bool) -> list[Row]:
    for _ in range(3):
        version = 0
        try:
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
