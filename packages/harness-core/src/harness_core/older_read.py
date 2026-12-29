"""What readers say of faults: out of a new answer in T3, a page that it names, or a file. Only the author of a message is its reader."""

import json
import os
import re
import time
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any, Final, NamedTuple

from harness_core import (
    credential_text,
    noticed,
    pieces,
    read_words,
    readings,
    t3_runs,
    threads,
)
from harness_core.neighbours import Row
from harness_core.threads import Address


class Said(NamedTuple):
    reader: Address
    at: float
    model: str
    text: str
    root: str = ""
    file: str = ""
    id: str = ""
    thread: str = ""
    """Where it stands. That is another one than the reader's if it was sent to somebody."""
    first: bool = False
    provider: str = ""


class Finding(NamedTuple):
    weight: str
    what: str
    path: str = ""
    line: int = 0
    also: str = ""
    base: str = ""
    day: str = ""
    came: str = ""
    source: str = ""
    known: str = ""
    piece: str | None = None
    """The number or the name of the piece with which it is due the same day, empty if the reader names none."""
    out: bool = False
    """It is about lines that nobody needs."""


class Heading(NamedTuple):
    name: str
    cause: str = ""
    under: str = ""
    ticket: str = ""


class Report(NamedTuple):
    head: Heading | None
    faults: list[Finding]
    wrong: list[str]


_GONE: Final = "GONE"
"""What readers wrote before a point that was repaired. Now only the commit that names it says that."""
_FIELD: Final = re.compile(
    r"(?:(?<=\s)|^)[*_]{0,2}(Where|When|From|With|Cause|Under|Ticket|Repair|Who|Until)[*_]{0,2}:[*_]{0,2}\s+"
)
_W: Final = rf"({'|'.join((*readings.ALL_WEIGHTS, _GONE))})"
_BEGINS: Final = re.compile(
    rf"^\W*(?:[A-Z]?\d+[.)]\s+)?(?:OLDER\s+)?\W*{_W}\b(?:\s*\([^()]*\))?[\s:*·—–.\])-]*"
)
_NEAR: Final = re.compile(rf"^(.{{0,60}}?)[\s(*]*\b{_W}\b(\W*)(.*)$", re.S)
_PASSING: Final = re.compile(r"(?=.*\w)(?!\W*[\w-]*\d[\w-]*\W*$).*[\w'’]\s*$", re.S)
"""What stands before a weight that is named in passing, as in "two of the LOW ones". Behind a number or a sign it is one."""
_LETTER: Final = re.compile(
    r"(?i)(?<![\w-])(critical|high|medium|low)(?=[*`]*\s*[:—–)\]])"
)
_TALK: Final = re.compile(
    r"IS IT THAT|\bREADY (?:yes|no)\b|^\W*(?:Asked|Seen|Limits of|Older faults)\b"
)
_PLACE: Final = re.compile(
    r"(?<![\w./])([\w./$@+-]*[\w$@+-]\.[A-Za-z]\w{0,5}):L?([1-9]\d{0,8})\b"
)
_FILE: Final = re.compile(r"(?<![\w./])([\w./$@+-]*/[\w$@+-]+\.[A-Za-z]\w{0,5})\b")
_BASE: Final = re.compile(
    r"(?i)(?:\b(?:in|at|base)\s+)?(?<![\w/.-])([0-9a-f]{7,64})\b:?"
)
_NONE: Final = re.compile(
    r"(?i)\W*(?:none|nothing|(?:verified|checked)\s+clean|no other findings?|no\s+[^\n.]*?\b(?:older|additional|separate|further))\b"  # fmt: skip
)
_TICKET: Final = re.compile(r"[A-Z][A-Z0-9_]*-\d+")
_CAME: Final = re.compile(r"([A-Z][A-Z0-9_]*-\d+|(?i:[a-f0-9]{7,64}))\b")
_LAST: Final = re.compile(r"\s+\([^()]*\)[.\s]*$")
_LINK: Final = re.compile(r"\[([^\[\]]*)\]\((?:file://)?([^()\s]*)\)")
_STAYS: Final = re.compile(rf"\s*#|\s*(?:[-*+]|\d+[.)])\s+\W*{_W}\b")
"""A heading, or a point that is about such a line."""
_PIECE: Final = re.compile(
    r"(?:(?:([A-Z][A-Z0-9_]*)-)?(\d+)|([^:·]{2,60}?))[\s*]*:[\s*]*(\S.*)", re.S
)
"""The number of its ticket, or the name of a piece that has none. A point can also begin with "404 for" or "UTF-8: "."""


_FRONT: Final = re.compile(r"^[\s•,.;:·—–-]+")
_HEADED: Final = re.compile(r"`?[\w./@-]+\.\w{1,5}(?::[\d, -]+)?`?:\s+(?=\S)")


def safe(text: str) -> bool:
    return not (
        any(x.sure for x in credential_text.find(text))
        or credential_text.NOTE.search(text)
    )


def _tidy(text: str) -> str:
    return " ".join(text.replace("**", "").split()).strip(" ·—–*_").removesuffix(".")


def _linked(link: re.Match[str]) -> str:
    """Two files can have the same name, and often only the address behind it says which one is meant."""
    before, there, _ = link[2].partition(f"/{link[1].partition(':')[0]}")
    return f"{before}/{link[1]}" if there and "/" not in link[1] else link[1]


def _finding(row: str, none: bool = False) -> Finding | None:
    """One entry in whatever form a reader has given it. It counts if it has a weight or a place, and nobody has to say more. With a place
    alone it is a MEDIUM, because somebody has to look at it. Below a "None" only a weight counts: what else stands there was looked at and
    is in order."""
    row = _LINK.sub(_linked, row)
    row = _LETTER.sub(lambda hit: hit[0].upper(), row[:80]) + row[80:]
    if hit := _BEGINS.match(row):
        weight, text = hit[1], row[hit.end() :]
    elif _NONE.match(row) or _TALK.search(row):
        return None
    elif (hit := _NEAR.match(row)) and (not _PASSING.match(hit[1]) or re.match(r"[*`)\]]*\s*[:·—–)\]]", hit[3])):  # fmt: skip
        weight, text = hit[2], f"{hit[1]} {'`' * hit[3].endswith('`')}{hit[4]}"
    elif not none and _PLACE.search(row):
        weight, text = "MEDIUM", row
    else:
        return None
    what, *more = _FIELD.split(text)
    said = {name: _tidy(value) for name, value in zip(more[::2], more[1::2], strict=True)}  # fmt: skip
    where, day = said.get("Where", ""), said.get("When", "")
    if not where and " · " in what:
        what, *rest = what.split(" · ")
        at = next((n for n, part in enumerate(rest) if _PLACE.search(part) or _FILE.search(part)), None)  # fmt: skip
        where = rest.pop(at) if at is not None else ""
        day = day or " · ".join(rest)
    where = where.replace("`", "")
    spot = _PLACE.search(where or what) or _FILE.search(where or what)
    also = where[: spot.start()] + where[spot.end() :] if where and spot else where
    base = _BASE.search(_PLACE.sub("", where or what))
    came = _CAME.match(said.get("With", ""))
    if came:
        also = f"{also} {said['With'][came.end() :]}"
    elif said.get("With"):
        also = f"{also} it came with {said['With']}"
    elif base and where.lower().startswith("not live yet"):
        came = base
    if spot and not where and (end := _LAST.search(what)) and spot[0] in end[0]:
        what = what[: end.start()]
    what = _tidy(_FRONT.sub("", what))
    if spot and not where and (front := _HEADED.match(what)) and spot[1].strip("`") in front[0]:  # fmt: skip
        what = what[front.end() :]
    if not re.search(r"\w{3}", what) or what.startswith("="):
        return None
    if day and re.fullmatch(r"[\w-]*\d[\w-]*", what):
        what = f"{what}: {_tidy(day)}"
    return Finding(
        weight,
        what,
        spot[1].replace("`", "") if spot else "",
        int(spot[2]) if spot and len(spot.groups()) > 1 else 0,
        re.sub(r"\s+([,.;])", r"\1", " ".join(_BASE.sub("", also).split())).strip(" ,;.").removeprefix("and "),
        base[1].lower() if base else "",
        _tidy(day),
        came[1] if came else "",
        said.get("From", ""),
        said.get("Repair", ""),
    )  # fmt: skip


def _piece(what: str, known: set[str], rows: int) -> tuple[str, str]:
    """The piece that a point names, and its words. Without a colon after it a number is none, and whoever counts their points begins
    with 1."""
    if hit := _PIECE.match(what):
        key, number, name, after = hit.groups()
        if number and (key or number in known or int(number) > rows):
            return f"{key}-{number}" if key else number, after
        if name and len(its := read_words.numbers(name) or {name}) == 1 and its <= known:  # fmt: skip
            return its.pop(), after
    return "", what


def parse(text: str, file: bool = False, own: bool = True) -> Report:
    """What stands under `## OLDER`, `## SAME DAY` and `## TOO MUCH`. A file can also hold the findings alone, or one group with a heading. The word about a
    piece often stands right below its last point, and is no part of that."""
    said = read_words.said(text, own)
    ready = {one.line for one in said} | {*read_words.odd(text)}
    text = "\n".join("" if n in ready and not _STAYS.match(line) else line for n, line in enumerate(text.split("\n"), 1))  # fmt: skip
    clean = pieces.prose(text)
    parts = [pieces.below(clean, one) for one in (readings.OLDER, readings.SAME_DAY, readings.TOO_MUCH)]  # fmt: skip
    head = None
    if file:
        first, _, rest = clean.strip().partition("\n")
        if first.startswith("# "):
            _, *more = _FIELD.split("\n" + rest.partition("\n##")[0])
            its = {name: _tidy(value) for name, value in zip(more[::2], more[1::2], strict=True)}  # fmt: skip
            head = Heading(_tidy(first[2:]), its.get("Cause", ""), its.get("Under", ""), its.get("Ticket", ""))  # fmt: skip
        if not any(part.strip() for part in parts):
            parts[0] = clean if not head else rest[rest.find("\n##") + 1 :]
    if head and (not head.name or head.name.startswith("<") or not safe(" ".join(head)) or any(key and not _TICKET.fullmatch(key) for key in head[2:])):  # fmt: skip
        return Report(None, [], ["The name of the group or its ticket isn't clear."])
    known = {name for one in said for name in read_words.numbers(one.unit) or {one.unit}}  # fmt: skip
    found: list[Finding] = []
    wrong: list[str] = []
    for part, due, out in zip(parts, (False, True, True), (False, False, True), strict=True):  # fmt: skip
        good, rest_, _ = pieces.findings(part)
        none = bool(_NONE.match(part.strip()))
        for row in (rows := [*good, *rest_]):
            if not (one := _finding(row, none)) or one.weight == _GONE:
                continue
            if not safe(row):
                wrong.append(f"An entry looks as if a key or a password stands in it, so it was left out: {one.path or 'without a place'}")  # fmt: skip
                continue
            if due:
                piece, what = _piece(one.what, known, len(rows))
                one = one._replace(piece=piece, what=what)
            if not one.what or one.what.startswith("<"):
                continue
            if out or readings.real(text, f"{one.what} {one.day}", True):
                found.append(one._replace(what=f"Nobody needs this, so it goes out again: {one.what}", out=True) if out else one)  # fmt: skip
            else:
                wrong.append(f"“{one.what[:120]}” doesn't say when it has hurt somebody, both times: `TWICE: <when, and where that stands>`. If the records don't show that, leave it out.")  # fmt: skip
    return Report(head, found, wrong)


_T: Final = "orchestration_v2_projection_threads"
_M: Final = "orchestration_v2_projection_messages"
_P: Final = "projection_projects"
_C: Final = "orchestration_v2_projection_subagents"
_COLUMNS: Final[dict[str, Mapping[str, str]]] = {
    _T: dict.fromkeys(
        ("thread_id", "project_id", "updated_at", "deleted_at", "payload_json"), "TEXT"
    ),
    _P: dict.fromkeys(("project_id", "workspace_root", "deleted_at"), "TEXT"),
    _C: dict.fromkeys(
        ("subagent_id", "thread_id", "child_thread_id", "payload_json"), "TEXT"
    ),
    _M: dict.fromkeys(
        ("thread_id", "message_id", "created_at", "payload_json", "role"), "TEXT"
    )
    | {"streaming": "INTEGER"},
}
_INDEXES: Final = {
    _T + "_project_updated_idx": ("project_id", "updated_at"),
    _M + "_thread_created_idx": ("thread_id", "created_at", "message_id"),
}
_ACTIVE: Final = f"""
 SELECT t.thread_id FROM {_P} p CROSS JOIN {_T} t INDEXED BY {_T}_project_updated_idx
 WHERE p.deleted_at IS NULL AND t.project_id=p.project_id AND t.updated_at>=? AND t.deleted_at IS NULL
"""
_ANSWERS: Final = f"""
 SELECT m.message_id, m.thread_id, m.role, m.streaming, m.created_at, p.workspace_root,
        CASE WHEN json_valid(t.payload_json) THEN json_extract(t.payload_json,'$.modelSelection.model') END,
        CASE WHEN NOT m.streaming AND json_valid(m.payload_json) THEN
          json_extract(m.payload_json,'$.text','$.createdBy','$.senderThreadId','$.linkedSender.environmentId','$.linkedSender.threadId','$.delegatedCompletion.taskIds') END,
        m.message_id = (SELECT x.message_id FROM {_M} x INDEXED BY {_M}_thread_created_idx
                         WHERE x.thread_id=m.thread_id ORDER BY x.created_at,x.message_id LIMIT 1)
 FROM json_each(?1) k CROSS JOIN {_M} m ON m.message_id=k.value
 CROSS JOIN {_T} t ON t.thread_id=m.thread_id CROSS JOIN {_P} p ON p.project_id=t.project_id
 WHERE m.role IN ('assistant','user') AND t.deleted_at IS NULL AND p.deleted_at IS NULL
   AND (m.streaming OR EXISTS(SELECT 1 FROM json_each(?2) w WHERE instr(m.payload_json,w.value))
        OR (m.role='user' AND instr(m.payload_json,'"delegatedCompletion"')))
"""
"""Marks in the first message, the order, are only examples. A user can be an agent with a verdict."""
_CHILDREN: Final = f"""
 SELECT c.subagent_id,c.child_thread_id,CASE WHEN json_valid(c.payload_json) THEN
        json_extract(c.payload_json,'$.result','$.remoteChild.environmentId','$.remoteChild.threadId','$.executedModel','$.model') END
 FROM json_each(?) k CROSS JOIN {_C} c ON c.subagent_id=k.value
"""


def _ask(until: float, sql: str, *args: str) -> list[tuple[Any, ...]]:
    if time.monotonic() >= until:
        raise TimeoutError
    with (
        t3_runs.table_reader(
            _COLUMNS, _INDEXES, functions=("json_extract", "json_valid", "instr")
        ) as db,
        t3_runs.deadline(db, until),
    ):
        return db.execute(sql, args).fetchall()


_BUDGET: Final = 5.0
_STRETCH: Final = 4 * 3600
"""A day took 13 seconds on the busiest store. Begin with a sixth of it and adapt to the actual cost."""


def messages(
    here: str, before: Row, now: float, marks: Sequence[str]
) -> tuple[list[Said], Row]:
    """What agents have said with one of these marks in it, from whoever it is. Several ask for it, each with a cursor of their own.

    One half open interval per look. Save its end only with the findings it brought. The first start is kept also if no day has
    fitted into the time yet. Only a timeout makes a stretch shorter: a good one has to get ahead too, though most of its time
    may go for the start."""
    start = before.get("at", now - 86400)
    if start > now:
        return [], before
    stop = min(now, start + before.get("span", _STRETCH))
    interval = max(0, now - before.get("look", now - 60))
    cursor: Row = {"at": start, "look": now, "first": before.get("first", now)}
    began = time.monotonic()
    until = began + _BUDGET
    try:
        said, pending = _stretch(
            here, before.get("pending", []), start, stop, until, marks
        )
    except TimeoutError:
        return [], {**before, **cursor, "span": max(0.001, (stop - start) / 2)}
    cursor.update(at=stop, pending=pending)
    if stop < now:
        elapsed = time.monotonic() - began
        cursor["span"] = max(
            2 * interval,
            stop - start,
            (stop - start) * min(2.0, 0.7 * _BUDGET / max(elapsed, 0.001)),
        )
    return said, cursor


def _stretch(
    here: str,
    unfinished: list[str],
    start: float,
    stop: float,
    until: float,
    marks: Sequence[str],
) -> tuple[list[Said], list[str]]:
    since = noticed.utc(start)
    active = [tid for (tid,) in _ask(until, _ACTIVE, since)]
    pending: list[str] = []
    said: list[Said] = []
    completions: dict[str, tuple[float, str]] = {}
    for batch in noticed.message_batches(active, unfinished, since, stop, until):
        for mid, thread, role, streaming, stamp, root, model, raw, first in _ask(
            until, _ANSWERS, batch, json.dumps(marks)
        ):
            if streaming:
                pending.append(mid)
                continue
            if not raw:
                continue
            text, by, local, remote, linked, tasks = json.loads(raw)
            if role == "user":
                if by == "agent" and tasks:
                    for task in tasks:
                        completions[task] = (
                            datetime.fromisoformat(stamp).timestamp(),
                            root,
                        )
                    continue
                if by != "agent" or not (local or linked):
                    continue
                reader = (remote or here, linked or local)
                model = ""
            else:
                reader = (here, thread)
            if isinstance(text, str) and any(x in text for x in marks):
                said.append(
                    Said(
                        reader,
                        datetime.fromisoformat(stamp).timestamp(),
                        threads.one_line(model, 100),
                        text,
                        root,
                        id=mid,
                        thread=thread,
                        first=bool(first),
                    )
                )
    if completions:
        for task, child, raw in _ask(until, _CHILDREN, json.dumps([*completions])):
            if raw:
                text, remote, linked, ran, model = json.loads(raw)
                at, root = completions[task]
                who = linked or child
                if who and isinstance(text, str) and any(x in text for x in marks):
                    said.append(
                        Said(
                            (remote or here, who),
                            at,
                            threads.one_line(ran or model, 100),
                            text,
                            root,
                            id=task,
                            thread=who,
                        )
                    )
    if time.monotonic() >= until:
        raise TimeoutError
    models = t3_runs.models_at(
        [(one.reader[1], one.at) for one in said if one.reader[0] == here], until=until
    )
    return [
        one._replace(model=ran.model, provider=ran.instance)
        if one.reader[0] == here and (ran := models.get((one.reader[1], one.at)))
        else one
        for one in said
    ], pending


class Page(NamedTuple):
    """A page as it stands now, when it was written, and whose it is."""

    path: str
    at: float
    text: str
    who: Address


_PAGE: Final = re.compile(r"(?<![\w./~-])(?:file://)?((?:~|/[\w@.+-]+)(?:/[\w@.+-]+)+\.md)\b")  # fmt: skip
_PAGE_SIZE: Final = 2 << 20
WATCHED_S: Final = 3 * 86_400
"""So long a page is looked at again after somebody has named it. One that wasn't written since then is no news."""


def pages(
    kept: dict[str, list[Any]], said: Iterable[Said], here: str, now: float
) -> tuple[list[Page], str]:
    """The pages that these messages name with their folder, each one again when it has changed, and why some can't be read. Every
    fifth report has its last word only there.

    Whoever asks keeps `kept` with their cursor: by path whose it is, when it was named last, how it looked, and whether that is
    sure. Messages come with it only if ".md" is among their marks. A folder can have two names. An order names a page before it
    is there: then it belongs to whoever got the order, and else to whoever sends it in. Only an order for it and an answer with
    it are sure. Whoever passes it on has it only until then."""
    for one in sorted(said, key=lambda one: one.at):
        for path in dict.fromkeys(_PAGE.findall(one.text)):
            path = os.path.realpath(Path(path).expanduser())
            own = one.reader[1] == one.thread
            try:
                there = os.stat(path).st_mtime <= one.at
            except OSError:
                there = False
            who = one.reader if there else (here, one.thread)
            if path not in kept:
                kept[path] = [*who, 0.0, "", False]
            row = kept[path]
            if own == there and not row[4]:
                row[0], row[1], row[4] = *who, True
            row[2] = max(row[2], one.at)
    for path in [path for path, row in kept.items() if row[2] < now - WATCHED_S]:
        del kept[path]
    found, failed = list[Page](), 0
    for path, row in kept.items():
        try:
            stat = os.stat(path)
            mark = f"{stat.st_size} {stat.st_mtime_ns}"
            if stat.st_size > _PAGE_SIZE:
                failed += 1
            elif mark != row[3]:
                text = Path(path).read_text(errors="replace")
                found.append(Page(path, stat.st_mtime, text, (row[0], row[1])))
                row[3] = mark
        except FileNotFoundError, NotADirectoryError:
            continue
        except OSError:
            failed += 1
    return found, f"{failed} pages can't be read" if failed else ""
