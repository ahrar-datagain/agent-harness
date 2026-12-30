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
    older,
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
    out: bool = False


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
_FIELD: Final = re.compile(r"(?:(?<=\s)|^)[*_]{0,2}(Where|When|From|With|Cause|Under|Ticket|Repair|Who|Until)[*_]{0,2}:[*_]{0,2}\s+")
_W: Final = rf"({'|'.join((*readings.ALL_WEIGHTS, _GONE))})"
_BEGINS: Final = re.compile(rf"^\W*(?:[A-Z]?\d+[.)]\s+)?(?:OLDER\s+)?\W*{_W}\b(?:\s*\([^()]*\))?[\s:*·—–.\])-]*")
_NEAR: Final = re.compile(rf"^(.{{0,60}}?)[\s(*]*\b{_W}\b(\W*)(.*)$", re.S)
_PASSING: Final = re.compile(r"(?=.*\w)(?!\W*[\w-]*\d[\w-]*\W*$).*[\w'’]\s*$", re.S)
_LETTER: Final = re.compile(r"(?i)(?<![\w-])(critical|high|medium|low)(?=[*`]*\s*[:—–)\]])")
_TALK: Final = re.compile(r"IS IT THAT|\bREADY (?:yes|no)\b|^\W*(?:Asked|Seen|Limits of|Older faults)\b")
_PLACE: Final = re.compile(r"(?<![\w./])([\w./$@+-]*[\w$@+-]\.[A-Za-z]\w{0,5}):L?([1-9]\d{0,8})\b")
_FILE: Final = re.compile(r"(?<![\w./])([\w./$@+-]*/[\w$@+-]+\.[A-Za-z]\w{0,5})\b")
_BASE: Final = re.compile(r"(?i)(?:\b(?:in|at|base)\s+)?(?<![\w/.-])([0-9a-f]{7,64})\b:?")
_NONE: Final = re.compile(r"(?i)\W*(?:none|nothing|(?:verified|checked)\s+clean|no other findings?|no\s+[^\n.]*?\b(?:older|additional|separate|further))\b")
_TICKET: Final = re.compile(r"[A-Z][A-Z0-9_]*-\d+")
_CAME: Final = re.compile(r"([A-Z][A-Z0-9_]*-\d+|(?i:[a-f0-9]{7,64}))\b")
_LAST: Final = re.compile(r"\s+\([^()]*\)[.\s]*$")
_LINK: Final = re.compile(r"\[([^\[\]]*)\]\((?:file://)?([^()\s]*)\)")
_STAYS: Final = re.compile(rf"\s*#|\s*(?:[-*+]|\d+[.)])\s+\W*{_W}\b")
_PIECE: Final = re.compile(r"(?:(?:([A-Z][A-Z0-9_]*)-)?(\d+)|([^:·]{2,60}?))[\s*]*:[\s*]*(\S.*)", re.S)


_FRONT: Final = re.compile(r"^[\s•,.;:·—–-]+")
_HEADED: Final = re.compile(r"`?[\w./@-]+\.\w{1,5}(?::[\d, -]+)?`?:\s+(?=\S)")


def safe(text: str) -> bool:
    return not (any(x.sure for x in credential_text.find(text)) or credential_text.NOTE.search(text))


def _tidy(text: str) -> str:
    return " ".join(text.replace("**", "").split()).strip(" ·—–*_").removesuffix(".")


def _linked(link: re.Match[str]) -> str:
    before, there, _ = link[2].partition(f"/{link[1].partition(':')[0]}")
    return f"{before}/{link[1]}" if there and "/" not in link[1] else link[1]


def _finding(row: str, none: bool = False) -> Finding | None:
    row = _LINK.sub(_linked, row)
    row = _LETTER.sub(lambda hit: hit[0].upper(), row[:80]) + row[80:]
    if hit := _BEGINS.match(row):
        weight, text = hit[1], row[hit.end() :]
    elif _NONE.match(row) or _TALK.search(row):
        return None
    elif (hit := _NEAR.match(row)) and (not _PASSING.match(hit[1]) or re.match(r"[*`)\]]*\s*[:·—–)\]]", hit[3])):
        weight, text = hit[2], f"{hit[1]} {'`' * hit[3].endswith('`')}{hit[4]}"
    elif not none and _PLACE.search(row):
        weight, text = "MEDIUM", row
    else:
        return None
    what, *more = _FIELD.split(text)
    said = {name: _tidy(value) for name, value in zip(more[::2], more[1::2], strict=True)}
    where, day = said.get("Where", ""), said.get("When", "")
    if not where and " · " in what:
        what, *rest = what.split(" · ")
        at = next((n for n, part in enumerate(rest) if _PLACE.search(part) or _FILE.search(part)), None)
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
    if spot and not where and (front := _HEADED.match(what)) and spot[1].strip("`") in front[0]:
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
    )


def _piece(what: str, known: set[str], rows: int) -> tuple[str, str]:
    if hit := _PIECE.match(what):
        key, number, name, after = hit.groups()
        if number and (key or number in known or int(number) > rows):
            return f"{key}-{number}" if key else number, after
        if name and len(its := read_words.numbers(name) or {name}) == 1 and its <= known:
            return its.pop(), after
    return "", what


def entries(part: str, due: bool, known: set[str], wrong: list[str], *, out: bool, reproduce: bool = False) -> Iterable[Finding]:
    good, rest_, _ = pieces.findings(part)
    none = bool(_NONE.match(part.strip()))
    for row in (rows := [*good, *rest_]):
        prefix, marker, observed = row.partition(" · OBSERVED:") if reproduce else (row, "", "")
        if not (one := _finding(prefix, none)) or one.weight == _GONE:
            continue
        if not safe(row):
            wrong.append(f"An entry looks as if a key or a password stands in it, so it was left out: {one.path or 'without a place'}")
            continue
        if marker:
            one = one._replace(day=one.day + marker + observed)
        if due:
            piece, what = _piece(one.what, known, len(rows))
            one = one._replace(piece=piece, what=what)
        if not one.what or one.what.startswith("<"):
            continue
        yield one._replace(what=f"Nobody needs this, so it goes out again: {one.what}", out=True) if out else one


_MEASUREMENT: Final = re.compile(r"[+-]?(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d+)?(?:%| \w+)?")
_UNOBSERVED: Final = frozenset(
    "could may might should will would maybe perhaps possibly probably presumably likely unlikely guess guessed untested unobserved tbd".split()
)


def _reproduced(one: Finding, base: str) -> bool:
    if not base or not one.path or not one.line or not base.startswith(one.base):
        return False
    labels = ("INPUT", "ACTION", "EXPECTED", "OBSERVED")
    parts = one.day.split(" · ", len(labels) - 1)
    if len(parts) != len(labels):
        return False
    values: list[str] = []
    for part, label in zip(parts, labels, strict=True):
        name, _, value = part.partition(":")
        value = value.strip()
        literal = label in ("EXPECTED", "OBSERVED") and value.startswith('OUTPUT "')
        if literal:
            try:
                value = json.loads(value.removeprefix("OUTPUT "))
            except json.JSONDecodeError:
                return False
        payload = value.strip(" `'\"‘’“”").strip()
        if literal and not payload:
            payload = value.strip()
        if name != label or not payload or payload.startswith("<"):
            return False
        if not literal:
            word = payload.strip(" *_:.")
            if word.upper() in (*labels, "OUTPUT"):
                return False
            if label == "OBSERVED" and not _MEASUREMENT.fullmatch(value):
                if not re.fullmatch(r"\w+|HTTP \d{3}|exit \d+", value) or not word or word.lower() in _UNOBSERVED:
                    return False
        if label in ("INPUT", "ACTION") and not re.search(r"\w", payload):
            return False
        values.append(payload.replace(",", "") if _MEASUREMENT.fullmatch(payload) else payload)
    return values[2] != values[3]


def reproduced(part: str, base: str, wrong: list[str]) -> list[Finding]:
    return reproductions(entries(part, False, set(), wrong, out=False, reproduce=True), base, wrong)


def reproductions(items: Iterable[Finding], base: str, wrong: list[str]) -> list[Finding]:
    accepted: dict[str, Finding] = {}
    for one in items:
        if not _reproduced(one, base):
            wrong.append(f"“{one.what[:120]}” needs a file and line and one reproduction on the earlier version. Use `{readings.REPRODUCTION}`.")
            continue
        key = older.number("", one.path, one.line, one.what[:3000])
        if key not in accepted or readings.ALL_WEIGHTS.index(one.weight) < readings.ALL_WEIGHTS.index(accepted[key].weight):
            accepted[key] = one
    return list(accepted.values())


def parse(
    text: str,
    file: bool = False,
    own: bool = True,
    *,
    reading: readings.Reading | None = None,
    manual: bool = False,
    reproduce_on: str | None = None,
    awaiting_order: bool = False,
) -> Report:
    said = read_words.said(text, own)
    ready = {one.line for one in said} | {*read_words.odd(text)}
    text = "\n".join("" if n in ready and not _STAYS.match(line) else line for n, line in enumerate(text.split("\n"), 1))
    clean = pieces.prose(text)
    if reading and reading.form == readings.REPRODUCE_FORM:
        reproduce_on = reading.base
    if reproduce_on is not None:
        short = True
    elif not reading and (file or manual):
        short = any(line.rstrip() == f"## {readings.TOO_MUCH}" for line in clean.splitlines())
    elif (short := readings.short_order(reading.form if reading else "", text)) is None:
        return Report(None, [], [readings.UNKNOWN_FORM])
    parts = [pieces.below(clean, one) for one in (readings.OLDER, readings.SAME_DAY, readings.TOO_MUCH)]
    head = None
    if file:
        first, _, rest = clean.strip().partition("\n")
        if first.startswith("# "):
            _, *more = _FIELD.split("\n" + rest.partition("\n##")[0])
            its = {name: _tidy(value) for name, value in zip(more[::2], more[1::2], strict=True)}
            head = Heading(_tidy(first[2:]), its.get("Cause", ""), its.get("Under", ""), its.get("Ticket", ""))
        if not any(part.strip() for part in parts):
            parts[0] = clean if not head else rest[rest.find("\n##") + 1 :]
    if head and (not head.name or head.name.startswith("<") or not safe(" ".join(head)) or any(key and not _TICKET.fullmatch(key) for key in head[2:])):
        return Report(None, [], ["The name of the group or its ticket isn't clear."])
    known = {name for one in said for name in read_words.numbers(one.unit) or {one.unit}}
    found: list[Finding] = []
    wrong: list[str] = []
    for part, due, out in zip(parts, (False, True, True), (False, False, True), strict=True):
        if reproduce_on is not None and not due:
            found.extend(reproduced(part, reproduce_on, wrong))
            continue
        for one in entries(part, due, known, wrong, out=out, reproduce=awaiting_order and not due):
            if awaiting_order or out or readings.real(short, f"{one.what} {one.day}", True):
                found.append(one)
            else:
                wrong.append(
                    f"“{one.what[:120]}” doesn't say when it has hurt somebody, both times: `TWICE: <when, and where that stands>`. If the records don't show that, leave it out."
                )
    return Report(head, found, wrong)


_T: Final = "orchestration_v2_projection_threads"
_M: Final = "orchestration_v2_projection_messages"
_P: Final = "projection_projects"
_C: Final = "orchestration_v2_projection_subagents"
_COLUMNS: Final[dict[str, Mapping[str, str]]] = {
    _T: dict.fromkeys(("thread_id", "project_id", "updated_at", "deleted_at", "payload_json"), "TEXT"),
    _P: dict.fromkeys(("project_id", "workspace_root", "deleted_at"), "TEXT"),
    _C: dict.fromkeys(("subagent_id", "thread_id", "child_thread_id", "payload_json"), "TEXT"),
    _M: dict.fromkeys(("thread_id", "message_id", "created_at", "payload_json", "role"), "TEXT") | {"streaming": "INTEGER"},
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
_CHILDREN: Final = f"""
 SELECT c.subagent_id,c.child_thread_id,CASE WHEN json_valid(c.payload_json) THEN
        json_extract(c.payload_json,'$.result','$.remoteChild.environmentId','$.remoteChild.threadId','$.executedModel','$.model') END
 FROM json_each(?) k CROSS JOIN {_C} c ON c.subagent_id=k.value
"""


def _ask(until: float, sql: str, *args: str) -> list[tuple[Any, ...]]:
    if time.monotonic() >= until:
        raise TimeoutError
    with (
        t3_runs.table_reader(_COLUMNS, _INDEXES, functions=("json_extract", "json_valid", "instr")) as db,
        t3_runs.deadline(db, until),
    ):
        return db.execute(sql, args).fetchall()


_BUDGET: Final = 5.0
_STRETCH: Final = 4 * 3600


def messages(here: str, before: Row, now: float, marks: Sequence[str]) -> tuple[list[Said], Row]:
    start = before.get("at", now - 86400)
    if start > now:
        return [], before
    stop = min(now, start + before.get("span", _STRETCH))
    interval = max(0, now - before.get("look", now - 60))
    cursor: Row = {"at": start, "look": now, "first": before.get("first", now)}
    began = time.monotonic()
    until = began + _BUDGET
    try:
        said, pending = _stretch(here, before.get("pending", []), start, stop, until, marks)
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
        for mid, thread, role, streaming, stamp, root, model, raw, first in _ask(until, _ANSWERS, batch, json.dumps(marks)):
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
    models = t3_runs.models_at([(one.reader[1], one.at) for one in said if one.reader[0] == here], until=until)
    return [
        one._replace(model=ran.model, provider=ran.instance) if one.reader[0] == here and (ran := models.get((one.reader[1], one.at))) else one for one in said
    ], pending


class Page(NamedTuple):
    path: str
    at: float
    text: str
    who: Address


_PAGE: Final = re.compile(r"(?<![\w./~-])(?:file://)?((?:~|/[\w@.+-]+)(?:/[\w@.+-]+)+\.md)\b")
_PAGE_SIZE: Final = 2 << 20
WATCHED_S: Final = 3 * 86_400


def pages(kept: dict[str, list[Any]], said: Iterable[Said], here: str, now: float) -> tuple[list[Page], str]:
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
