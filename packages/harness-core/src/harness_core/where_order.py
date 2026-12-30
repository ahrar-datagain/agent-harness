import json
import re
import time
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
_ASSIGNMENT: Final = "Act as the {} sub-agent for this task"
_ROLE: Final = re.compile(_ASSIGNMENT.format(r"(\w+)") + r"\.\s*")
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
    conversations, messages, runs, tasks = rows + "threads", rows + "messages", rows + "runs", rows + "subagents"
    columns: Mapping[str, Mapping[str, str]] = {
        conversations: dict.fromkeys(("thread_id", "payload_json"), "TEXT"),
        messages: dict.fromkeys(("thread_id", "message_id", "run_id", "role", "updated_at", "payload_json"), "TEXT"),
        runs: dict.fromkeys(("thread_id", "run_id", "status", "payload_json"), "TEXT") | {"ordinal": "INTEGER"},
        tasks: dict.fromkeys(("subagent_id", "thread_id", "child_thread_id"), "TEXT"),
    }
    latest, active = messages + "_latest_user_idx", runs + "_thread_status_idx"
    indexes = {latest: ("thread_id", "updated_at", "message_id"), active: ("thread_id", "status")}
    query = f"""
        WITH delegation AS (
          SELECT t.thread_id, r.run_id, r.ordinal,
                 CASE WHEN json_extract(t.payload_json, '$.lineage.relationshipToParent') = 'subagent'
                      THEN json_extract(t.payload_json, '$.lineage.parentThreadId') END AS parent,
                 json_extract(t.payload_json, '$.delegatedFrom.threadId') AS remote,
                 json_extract(t.payload_json, '$.delegatedFrom.environmentId') AS environment,
                 json_extract(r.payload_json, '$.delegatedTaskId') AS task,
                 json_extract(r.payload_json, '$.freshContext') AS fresh
          FROM {conversations} t JOIN {runs} r ON r.run_id = (
               SELECT a.run_id FROM {runs} a INDEXED BY {active}
                WHERE a.thread_id = t.thread_id AND a.status IN ('starting', 'running', 'waiting')
                ORDER BY a.ordinal DESC LIMIT 1)
          WHERE t.thread_id = ?1 AND {threads.OPEN_THREAD} AND NOT ({threads.DEPARTED})
        ), orders AS (
          SELECT m.updated_at, m.message_id,
                 CASE WHEN json_extract(m.payload_json, '$.createdBy') IS NOT 'agent' THEN NULL
                      WHEN json_extract(h.payload_json, '$.delegatedTaskId') IS NOT NULL AND s.subagent_id IS NULL THEN NULL
                      WHEN d.parent = json_extract(m.payload_json, '$.senderThreadId')
                        OR (d.remote = json_extract(m.payload_json, '$.linkedSender.threadId')
                            AND d.environment = json_extract(m.payload_json, '$.linkedSender.environmentId'))
                      THEN json_extract(m.payload_json, '$.text')
                      WHEN h.run_id <> d.run_id AND json_extract(m.payload_json, '$.creationSource') = 'provider'
                       AND json_extract(m.payload_json, '$.senderThreadId') IS NULL AND json_extract(m.payload_json, '$.linkedSender') IS NULL
                      THEN ''
                 END AS body,
                 CASE WHEN json_extract(h.payload_json, '$.freshContext')
                      THEN coalesce(m.message_id = json_extract(h.payload_json, '$.userMessageId'), 1)
                      WHEN h.run_id = d.run_id AND d.task IS NULL AND d.remote IS NULL
                      THEN m.message_id = json_extract(h.payload_json, '$.userMessageId')
                 END AS starts_here
            FROM delegation d CROSS JOIN {messages} m INDEXED BY {latest} ON m.thread_id = d.thread_id AND m.role = 'user'
            JOIN {runs} h ON h.run_id = m.run_id AND h.thread_id = d.thread_id
            LEFT JOIN {tasks} s ON s.subagent_id = json_extract(h.payload_json, '$.delegatedTaskId')
                  AND s.thread_id = d.parent AND s.child_thread_id = d.thread_id
           WHERE (d.parent IS NOT NULL OR d.remote IS NOT NULL)
             AND (SELECT 1 FROM {messages} u INDEXED BY {latest}
                   WHERE u.thread_id = d.thread_id AND u.role = 'user' AND u.run_id = d.run_id LIMIT 1)
             AND (h.run_id = d.run_id OR (h.ordinal < d.ordinal AND h.status = 'completed'
                  AND (d.task IS NOT NULL OR d.remote IS NOT NULL) AND d.fresh IS NOT 1))
        )
        SELECT body GLOB ?3 FROM orders
         WHERE body IS NULL OR starts_here OR body GLOB ?2
         ORDER BY updated_at DESC, message_id DESC LIMIT 1
    """
    functions = ("json_valid", "json_extract", "coalesce", "glob")
    with (
        t3_runs.table_reader(columns, indexes, functions=functions, queries=("delegation", "orders"), wait=0) as db,
        t3_runs.deadline(db, time.monotonic() + WAIT_S),
    ):
        row = db.execute(query, (me, _ASSIGNMENT.format("*") + ".*", _ASSIGNMENT.format("review") + ".*")).fetchone()
    return bool(row and row[0])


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
