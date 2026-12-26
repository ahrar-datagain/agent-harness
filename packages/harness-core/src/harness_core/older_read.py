"""Read older findings out of a file or a new T3 answer. Only the author of a message is its reader."""

import json
import re
import time
from collections.abc import Mapping
from datetime import datetime
from pathlib import PurePosixPath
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
    r"(?i)\W*(?:none|nothing|no\s+[^\n.]*?\b(?:older|additional|separate|further))\b"
)
_TITLE: Final = re.compile(r"^###\s+(CRITICAL|HIGH|MEDIUM|LOW):\s+(.+)$")
_TICKET: Final = re.compile(r"[A-Z][A-Z0-9_]*-\d+")
_BLANK: Final = re.compile(r"<[^>\n]+>")


def safe(text: str) -> bool:
    return not (
        any(x.sure for x in credential_text.find(text))
        or credential_text.NOTE.search(text)
    )


def parse(text: str, manual: bool = False) -> Report:
    """Only an explicit section counts in a conversation. From a file accept a heading for the whole group."""
    clean = pieces.prose(text)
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
    for section in re.split(r"(?m)(?=^#{1,3} )", body):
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
        location = data.get("Where", "")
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
            _BLANK.fullmatch(value.strip(" `*_."))
            for value in (title[2], location, day)
        ) or not safe(section):
            wrong.append("A blank or a possible secret was left out.")
        elif not where or not day or len(data) != len(fields):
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
                    title[1],
                    title[2],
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
# The first message is the order. A role called user can also be an agent sending its verdict.
_ANSWERS: Final = f"""
 SELECT m.message_id, m.thread_id, m.role, m.streaming, m.created_at, p.workspace_root,
        CASE WHEN json_valid(t.payload_json) THEN json_extract(t.payload_json,'$.modelSelection.model') END,
        CASE WHEN NOT m.streaming AND json_valid(m.payload_json) THEN
          json_extract(m.payload_json,'$.text','$.createdBy','$.senderThreadId','$.linkedSender.environmentId','$.linkedSender.threadId','$.delegatedCompletion.taskIds') END
 FROM json_each(?) k CROSS JOIN {_M} m ON m.message_id=k.value
 CROSS JOIN {_T} t ON t.thread_id=m.thread_id CROSS JOIN {_P} p ON p.project_id=t.project_id
 WHERE m.role IN ('assistant','user') AND t.deleted_at IS NULL AND p.deleted_at IS NULL
   AND (m.streaming OR instr(m.payload_json,'## OLDER')
        OR (m.role='user' AND instr(m.payload_json,'"delegatedCompletion"')))
   AND m.message_id != (SELECT x.message_id FROM {_M} x INDEXED BY {_M}_thread_created_idx
                          WHERE x.thread_id=m.thread_id ORDER BY x.created_at,x.message_id LIMIT 1)
"""
_CHILDREN: Final = f"""
 SELECT c.subagent_id,c.child_thread_id,CASE WHEN json_valid(c.payload_json) THEN
        json_extract(c.payload_json,'$.result','$.remoteChild.environmentId','$.remoteChild.threadId','$.executedModel','$.model') END
 FROM json_each(?) k CROSS JOIN {_C} c ON c.subagent_id=k.value
"""


def _ask(until: float, sql: str, arg: str) -> list[tuple[Any, ...]]:
    if time.monotonic() >= until:
        raise TimeoutError
    with t3_runs.table_reader(
        _COLUMNS, _INDEXES, functions=("json_extract", "json_valid", "instr")
    ) as db:
        db.set_progress_handler(lambda: time.monotonic() >= until, 10000)
        try:
            return db.execute(sql, (arg,)).fetchall()
        finally:
            db.set_progress_handler(None, 0)


def messages(here: str, before: Row, now: float) -> tuple[list[Said], Row]:
    """Remember unfinished replies. Advance only with the same transaction that kept their findings."""
    until = time.monotonic() + 30
    since = noticed.utc(before.get("at", now - 86400))
    active = [tid for (tid,) in _ask(until, _ACTIVE, since)]
    pending: list[str] = []
    said: list[Said] = []
    completions: dict[str, tuple[float, str]] = {}
    for batch in noticed.message_batches(
        active, before.get("pending", []), since, now, until
    ):
        for mid, thread, role, streaming, stamp, root, model, raw in _ask(
            until, _ANSWERS, batch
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
            if isinstance(text, str) and "## OLDER" in text:
                said.append(
                    Said(
                        reader,
                        datetime.fromisoformat(stamp).timestamp(),
                        threads.one_line(model, 100),
                        text,
                        root,
                    )
                )
    if completions:
        for task, child, raw in _ask(until, _CHILDREN, json.dumps([*completions])):
            if raw:
                text, remote, linked, ran, model = json.loads(raw)
                at, root = completions[task]
                if (linked or child) and isinstance(text, str) and "## OLDER" in text:
                    said.append(
                        Said(
                            (remote or here, linked or child),
                            at,
                            threads.one_line(ran or model, 100),
                            text,
                            root,
                        )
                    )
    models = t3_runs.models_at(
        [(one.reader[1], one.at) for one in said if one.reader[0] == here]
    )
    return [
        one._replace(model=ran.model)
        if one.reader[0] == here and (ran := models.get((one.reader[1], one.at)))
        else one
        for one in said
    ], {"at": now, "pending": pending}
