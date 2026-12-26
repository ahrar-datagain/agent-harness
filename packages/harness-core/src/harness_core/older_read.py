"""Read older findings out of a file or a new T3 answer. Only the author of a message is its reader."""

import json
import os
import re
import time
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any, Final, NamedTuple

from harness_core import credential_text, noticed, pieces, t3_runs, threads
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
    # The thread in which it stands. That is another one than the reader's if it was sent to somebody.
    thread: str = ""
    first: bool = False
    provider: str = ""


class Finding(NamedTuple):
    weight: str
    what: str
    path: str
    line: int
    base: str
    day: str
    came: str
    source: str
    also: str = ""
    repair: str = ""
    mended: str = ""


class Heading(NamedTuple):
    name: str
    cause: str
    under: str
    ticket: str
    who: str = ""
    until: str = ""


class Report(NamedTuple):
    head: Heading | None
    faults: list[Finding]
    wrong: list[str]


_FIELD: Final = re.compile(
    r"^(Where|When|From|With|Cause|Under|Ticket|Repair|Mended|Who|Until):[ \t]*(.+)$",
    re.M,
)
_PLACE: Final = re.compile(r"(?<![\w./])([\w./$@+-]+):([1-9]\d{0,8})\b")
_BASE: Final = re.compile(r"(?i)\b[0-9a-f]{7,64}\b")
_NONE: Final = re.compile(
    r"(?i)\W*(?:none|nothing|no other findings?|no\s+[^\n.]*?\b(?:older|additional|separate|further))\b"
)
_TITLE: Final = re.compile(
    r"^###\s+(?P<number>O\d+\.\s+)?(?P<weight>CRITICAL|HIGH|MEDIUM|LOW):\s+(?P<what>.+)$"
)
_ITEM: Final = re.compile(r"^(?:[-*+]|\d+[.)])\s+")
_NUMBER: Final = re.compile(r"^O\d+\.\s+")
_BRACKETS: Final = re.compile(r"\s+\(([^()]+)\)\.?$")
_SUMMARY: Final = re.compile(
    r"OLDER (CRITICAL|HIGH|MEDIUM|LOW) (`?[^\s]+`?)\s+·\s+(.+?)\s+·\s+(.+)"
)
_LABEL: Final = re.compile(
    r"(Where|When|With|From|CRITICAL|HIGH|MEDIUM|LOW)(?:\*\*)?([:.])"
)
_TICKET: Final = re.compile(r"[A-Z][A-Z0-9_]*-\d+")
_BLANK: Final = re.compile(r"<[^>\n]+>")


def safe(text: str) -> bool:
    return not (
        any(x.sure for x in credential_text.find(text))
        or credential_text.NOTE.search(text)
    )


def _plain(line: str) -> str:
    """Accept list entries and bold labels without changing the words after them."""
    text, item = _ITEM.subn("", line.strip(), count=1)
    heading = text.startswith("### ")
    label = text.removeprefix("### ").lstrip()
    bold = label.startswith("**")
    label = label.removeprefix("**")
    number = _NUMBER.match(label) if item else None
    if number:
        label = label[number.end() :]
    if not (match := _LABEL.match(label)):
        return line
    weight = match[1].isupper()
    if weight and not (heading or item):
        return line
    if not weight and (heading or match[2] != ":"):
        return line
    value = label[match.end() :]
    if bold and "**" not in match[0]:
        value = (
            value.removeprefix("**")
            if value.startswith("**")
            else value.removesuffix("**")
        )
    if weight and bold:
        value = value.replace("**", "")
    return (
        ("### " if weight else "")
        + (number[0] if number else "")
        + match[1]
        + ": "
        + value.strip()
    )


def _summaries(text: str) -> list[tuple[str, str, str, str]]:
    """Only an explicit OLDER line in the final verdict can fill a gap. Leave examples alone."""
    rows = pieces.below(text, "Verdict").strip().splitlines()
    if (
        len(rows) < 4
        or rows[0].strip() not in ("```", "```text")
        or not re.fullmatch(
            r"VERDICT [0-9a-f]{8} (?:GO|FIX) [0-9a-f]{40,64}", rows[1].strip()
        )
    ):
        return []
    found: list[tuple[str, str, str, str]] = []
    for row in rows[2:]:
        if row.strip() == "```":
            return found
        if (m := _SUMMARY.fullmatch(row.strip())) and _PLACE.fullmatch(
            path := m[2].strip("`")
        ):
            found.append((m[1], path, m[3], m[4]))
    return []


def _sections(body: str, summaries: list[tuple[str, str, str, str]]) -> list[str]:
    """Prefer complete fields. Use the matching verdict line once for a place described in prose."""
    parts = re.split(r"(?m)(?=^#{1,3} )", body)
    for weight, location, what, when in summaries:
        path, line = location.rsplit(":", 1)
        for index, part in enumerate(parts):
            title = _TITLE.fullmatch(part.partition("\n")[0].strip())
            if not title or title["weight"] != weight:
                continue
            fields = dict(_FIELD.findall(part))
            matches = any(
                n == line
                and (
                    p == path
                    or p.endswith("/" + path)
                    or "/" not in p
                    and path.endswith("/" + p)
                )
                for p, n in _PLACE.findall(fields.get("Where", part))
            )
            if title["what"] != what and not matches:
                continue
            if not fields:
                parts[index] = f"### {weight}: {what}\nWhere: {location}\nWhen: {when}"
            else:
                if "Where" not in fields:
                    parts[index] += f"\nWhere: {location}"
                if "When" not in fields:
                    parts[index] += f"\nWhen: {when}"
            break
        else:
            parts.append(f"### {weight}: {what}\nWhere: {location}\nWhen: {when}")
    return parts


def parse(text: str, manual: bool = False) -> Report:
    """Only an explicit section counts in a conversation. From a file accept a heading for the whole group."""
    clean = "\n".join(_plain(line) for line in pieces.prose(text).splitlines())
    body = pieces.below(clean, "OLDER")
    if not manual and (
        not body.strip()
        or (
            _NONE.match(body)
            and not any(_TITLE.fullmatch(x) for x in body.splitlines())
        )
    ):
        return Report(None, [], [])
    head = None
    if manual:
        body = body or clean
        before = clean.partition("###")[0].strip()
        if before.startswith("# "):
            meta = {k: v.strip() for k, v in _FIELD.findall(before)}
            head = Heading(
                before.splitlines()[0][2:].strip(),
                meta.get("Cause", ""),
                meta.get("Under", ""),
                meta.get("Ticket", ""),
                meta.get("Who", ""),
                meta.get("Until", ""),
            )
            if (
                not head.name
                or _BLANK.fullmatch(head.name.strip(" `*_."))
                or not safe(before)
                or (head.until and not head.who)
                or any(not _TICKET.fullmatch(key) for key in head[2:4] if key)
            ):
                return Report(None, [], ["The group heading or ticket is not clear."])
    wrong: list[str] = []
    found: list[Finding] = []
    for section in _sections(body, [] if manual else _summaries(text)):
        first = section.partition("\n")[0].strip()
        if re.match(r"^#+ (?:SAME DAY|Verdict)\b", first, re.I):
            break
        if not section.strip() or first.startswith("# "):
            continue
        if not (title := _TITLE.fullmatch(first)):
            if first.startswith("###") and "Where:" not in section:
                break
            if (
                "Where:" in section
                or "When:" in section
                or re.search(r"(?m)^[-*] (CRITICAL|HIGH|MEDIUM|LOW)", section)
            ):
                wrong.append("A finding needs a heading with its weight.")
            continue
        fields = _FIELD.findall(section)
        data = {k: v.strip().replace(chr(96), "") for k, v in fields}
        what = title["what"]
        location = data.get("Where", "")
        inline = _BRACKETS.search(what) if title["number"] and not location else None
        if inline:
            location = inline[1].replace("`", "")
            what = what[: inline.start()]
        where = _PLACE.search(location)
        base = _BASE.search(_PLACE.sub("", location))
        day, came = data.get("When", ""), data.get("With", "")
        reference = re.match(r"([A-Z][A-Z0-9_]*-\d+|[a-fA-F0-9]{7,64})\b(.*)", came)
        if reference:
            came = reference[1]
        mended = data.get("Mended", "")
        if mended and (not manual or not re.fullmatch(r"[0-9a-fA-F]{7,64}", mended)):
            wrong.append("Mended needs one commit in a file.")
        elif any(
            _BLANK.fullmatch(value.strip(" `*_.")) for value in (what, location, day)
        ) or not safe(section):
            wrong.append("A blank or a possible secret was left out.")
        elif not where or (not day and not inline) or len(data) != len(fields):
            wrong.append("Give one Where with a file and line, and one When.")
        elif came and not (
            _TICKET.fullmatch(came) or re.fullmatch("[a-fA-F0-9]{7,64}", came)
        ):
            wrong.append("With needs a ticket or commit.")
        elif (
            PurePosixPath(where[1]).is_absolute()
            or ".." in PurePosixPath(where[1]).parts
            or not where[1].isprintable()
        ):
            wrong.append("Give the file from the root of the repository.")
        else:
            more = location[: where.start()] + location[where.end() :]
            if base:
                more = re.sub(
                    r"(?i)\b(?:in |at |base )?" + base[0] + r"\b", "", more, count=1
                )
            more = more.strip(" ,;.").removeprefix("and ")
            if reference and reference[2]:
                more = " ".join(filter(None, (more, reference[2].strip(" ,;."))))
            if location.lower().startswith("not live yet:") and not came and base:
                came = base[0].lower()
            found.append(
                Finding(
                    title["weight"],
                    what,
                    str(PurePosixPath(where[1])),
                    int(where[2]),
                    base[0].lower() if base else "",
                    day,
                    came,
                    data.get("From", ""),
                    more,
                    data.get("Repair", ""),
                    mended.lower(),
                )
            )
    if not found and not wrong and (manual or body.strip()):
        wrong.append("No complete older finding was understood.")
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
# The first message is the order, so its marks are only examples. A role called user can also be an agent sending its verdict.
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
    here: str, before: Row, now: float, marks: Sequence[str] = ("## OLDER",)
) -> tuple[list[Said], Row]:
    """What agents have said with one of these marks in it, from whoever it is. Several ask for it, each with a cursor of their own.

    One half open interval per look. Save its end only with the findings it brought."""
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
        # Pin the first start even when no day has fitted yet. Keep unfinished messages as they were.
        return [], {**before, **cursor, "span": max(0.001, (stop - start) / 2)}
    cursor.update(at=stop, pending=pending)
    if stop < now:
        elapsed = time.monotonic() - began
        # Fixed overhead can consume most of the budget even for an empty interval.
        # Only a timeout shortens a stretch. A successful one must also clear some backlog.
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
    """A page as it stands now, and whose it is. `since` is when it was named first, if that was only now: how old its lines are
    then, nobody has seen."""

    path: str
    at: float
    text: str
    who: Address
    since: float | None


_PAGE: Final = re.compile(r"(?<![\w./~-])(?:file://)?((?:~|/[\w@.+-]+)(?:/[\w@.+-]+)+\.md)\b")  # fmt: skip
_PAGE_SIZE: Final = 2 << 20
WATCHED_S: Final = 3 * 86_400
"""So long a page is looked at again after somebody has named it."""


def pages(
    kept: dict[str, list[Any]], said: Iterable[Said], here: str, now: float
) -> tuple[list[Page], str]:
    """The pages that these messages name with their folder, each one again when it has changed, and why some can't be read. Every
    fifth report has its last word only there.

    Whoever asks keeps `kept` with their cursor: by path whose it is, when it was named last, how it looked, and whether that is
    sure. Messages come with it only if ".md" is among their marks."""
    first: dict[str, float] = {}
    for one in sorted(said, key=lambda one: one.at):
        for path in dict.fromkeys(_PAGE.findall(one.text)):
            # A folder can have two names.
            path = os.path.realpath(Path(path).expanduser())
            own = one.reader[1] == one.thread
            try:
                there = os.stat(path).st_mtime <= one.at
            except OSError:
                there = False
            # An order names a page before it is there. Then it is of whoever got the order, and else of whoever sends it in.
            who = one.reader if there else (here, one.thread)
            if path not in kept:
                first[path] = one.at
                kept[path] = [*who, 0.0, "", False]
            row = kept[path]
            # Sure is only an order for it, and an answer with it. Whoever passes it on or announces it has it only until then.
            if own == there and not row[4]:
                row[0], row[1], row[4] = *who, True
            row[2] = max(row[2], one.at)
    for path in [path for path, row in kept.items() if row[2] < now - WATCHED_S]:
        del kept[path]
    found, failed = list[Page](), 0
    for path, row in kept.items():
        try:
            stat = os.stat(path)
            mark = f"{stat.st_mtime_ns} {stat.st_size}"
            if stat.st_size > _PAGE_SIZE:
                failed += 1
            elif mark != row[3]:
                text = Path(path).read_text(errors="replace")
                found.append(Page(path, stat.st_mtime, text, (row[0], row[1]), first.get(path)))  # fmt: skip
                row[3] = mark
        except FileNotFoundError, NotADirectoryError:
            continue
        except OSError:
            failed += 1
    return found, f"{failed} pages can't be read" if failed else ""
