import json
import re
from collections.abc import Mapping
from contextlib import suppress
from pathlib import Path
from typing import Any, Final, NamedTuple, cast
from urllib.parse import unquote

from harness_core import (
    goes_on,
    migration_view,
    neighbours,
    packet,
    t3_runs,
    threads,
    where,
    where_named,
)

type Row = Mapping[str, Any]

FIRST: Final = 4_000
SHORT: Final = 2_500
WAIT_S: Final = 3.0
ABOVE: Final = (
    "Where your order may belong, looked up by a program from its words, in {}. A beginning and not a list of everything: some of it"
    " won't fit, and what has to change can also lie elsewhere."
)
_FILE: Final = re.compile(r"(?<![\w.])(?:~|/)[\w./@+-]+\.(?:md|txt)\b")
_SENT: Final = re.compile(
    r"\s*(?:<t3_code_instructions>.*?</t3_code_instructions>\s*)?"
    r'\[T3 Code: the agent in T3 thread "[^"]{1,300}"(?: on linked environment "[^"]{1,300}")? sent this message, not the user\.\]\s*',
    re.S,
)
_ROLE: Final = re.compile(r"Act as the (\w+) sub-agent for this task\.\s*")
_LINK: Final = re.compile(r"Read the message with t3_thread_read (\{.*\})\s*\Z", re.S)
_ITEM: Final = "turn-item:message:"
_OTHERS: Final = ("implementation", "design", "test", "research")
_READ_ONLY: Final = re.compile(
    r"^\s*(?:[#*]+\s*)?(?:read[- ]only|review[- ]only|research(?:[- ]only)?)\s*(?:[.:·—]|$)",
    re.I,
)


class Came(NamedTuple):
    title: str
    role: str
    text: str
    first: bool


def arrived(me: str, body: str) -> Came | None:
    link = _LINK.match(body)
    message = unquote(str(json.loads(link[1])["itemId"]).removeprefix(_ITEM)) if link else ""
    if not (came := threads.came(me, message)):
        return None
    body = came.text or body
    role = _ROLE.match(body)
    same = message == came.first if message else _begin(body) == _begin(came.first_text)
    its = role or _ROLE.match(came.first_text)
    return Came(came.title, its[1] if its else "", body[role.end() :] if role else body, same)


def reviewing(me: str) -> bool:
    rows = "orchestration_v2_projection_"
    conversations, messages, runs = rows + "threads", rows + "messages", rows + "runs"
    columns: Mapping[str, Mapping[str, str]] = {
        conversations: dict.fromkeys(("thread_id", "payload_json"), "TEXT"),
        messages: dict.fromkeys(("thread_id", "message_id", "run_id", "role", "updated_at", "payload_json"), "TEXT"),
        runs: dict.fromkeys(("thread_id", "run_id", "status"), "TEXT"),
    }
    latest, active = messages + "_latest_user_idx", runs + "_thread_status_idx"
    indexes = {latest: ("thread_id", "updated_at", "message_id"), active: ("thread_id", "status")}
    query = f"""
        SELECT json_extract(m.payload_json, '$.text')
          FROM {conversations} t JOIN {runs} r INDEXED BY {active} ON r.thread_id = t.thread_id
          JOIN {messages} m ON m.message_id = (
               SELECT u.message_id FROM {messages} u INDEXED BY {latest}
                WHERE u.thread_id = t.thread_id AND u.role = 'user' AND u.run_id = r.run_id
                ORDER BY u.updated_at DESC, u.message_id DESC LIMIT 1)
         WHERE t.thread_id = ? AND {threads.OPEN_THREAD} AND NOT ({threads.DEPARTED})
           AND r.status IN ('starting', 'running', 'waiting')
           AND json_extract(m.payload_json, '$.createdBy') = 'agent'
           AND ((json_extract(t.payload_json, '$.lineage.relationshipToParent') = 'subagent'
                 AND json_extract(t.payload_json, '$.lineage.parentThreadId') = json_extract(m.payload_json, '$.senderThreadId'))
             OR (json_extract(t.payload_json, '$.delegatedFrom.threadId') = json_extract(m.payload_json, '$.linkedSender.threadId')
                 AND json_extract(t.payload_json, '$.delegatedFrom.environmentId') = json_extract(m.payload_json, '$.linkedSender.environmentId')))
    """
    with t3_runs.table_reader(columns, indexes, functions=("json_valid", "json_extract", "coalesce"), wait=0) as db:
        row = db.execute(query, (me,)).fetchone()
    return bool(row and isinstance(row[0], str) and (role := _ROLE.match(row[0])) and role[1] == "review")


def _begin(text: str) -> str:
    return " ".join(text[:2000].split())[:500]


def sent(payload: Row) -> str:
    said = asked(payload)
    return said[by.end() :] if (by := _SENT.match(said)) else ""


def asked(payload: Row) -> str:
    steps = payload.get("invocationNum")
    said = payload.get("prompt" if steps is None else "lastUserInput")
    return said if isinstance(said, str) and not steps else ""


def folder(payload: Row) -> str:
    spaces: object = payload.get("workspacePaths")
    first = next(iter(cast(list[object], spaces)), "") if isinstance(spaces, list) else ""
    return str(payload.get("cwd") or first or "")


def _named(order: str) -> str:
    for name in _FILE.findall(order) if len(order) < SHORT else ():
        with suppress(OSError, RuntimeError):
            with Path(name).expanduser().open(encoding="utf-8", errors="replace") as file:
                if text := file.read(FIRST):
                    return text
    return ""


def wishes(came: Came) -> list[str]:
    name, order = (came.title, came.text) if came.first else packet.new_piece(came.text)
    if not order:
        return []
    more = [order[:FIRST], *filter(None, [_named(order)])]
    return [name, *(f"{name}\n{text}" for text in more)]


def _changes(came: Came, me: str) -> bool:
    if came.role in ("review", "research") or (came.role not in _OTHERS and goes_on.reads(came.title)):
        return False
    if _READ_ONLY.match(came.title) or _READ_ONLY.match(came.text):
        return False
    return came.role == "implementation" or threads.got_a_folder(me)


def said(payload: Row, me: str) -> str:
    def answer() -> str:
        with suppress(*neighbours.broken(), LookupError):
            if not (root := folder(payload)):
                return ""
            message = asked(payload)
            if body := sent(payload):
                came = arrived(me, body) if me else None
                if came and (its := wishes(came)) and _changes(came, me):
                    return where.places(Path(root), its, ABOVE, WAIT_S)
                message = came.text if came else body
            return where_named.said(Path(root), message, WAIT_S)
        return ""

    return migration_view.in_time(answer, "where", WAIT_S)
