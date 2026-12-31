import itertools
import json
import os
import re
import sqlite3
from collections import Counter
from collections.abc import Collection, Mapping
from typing import Final, NamedTuple

from harness_core import readings, t3_runs, threads, ticket_of, who_hears
from harness_core.errors import HarnessError

_KIND: Final = r"(?:piece|task|unit(?! tests?\b)|job|order)"
_GIVES: Final = re.compile(
    rf"\byour (?:new|next) {_KIND}\b|\b(?:new|next) {_KIND}(?: of work)? for you\b|\b(?:this is|gives you|here is) a new {_KIND}\b"
    rf"|^\W*(?:the )?(?:new|next) {_KIND}\b",
    re.I | re.M,
)
_LATER: Final = re.compile(
    rf"\badds?\b.{{0,20}}\bnext {_KIND}\b|\bcomes? first\b|\bnext {_KIND},? (?:after|once|when)\b|\bkeep it for later\b",
    re.I | re.S,
)
_FEW: Final = 700


def gives_piece(text: str) -> bool:
    top = _plain(text)[:_FEW]
    its = _GIVES.search(top)
    return bool(its and not _LATER.search(_paragraph(top, its)) and not readings.marked(top[: its.end()]))


def _paragraph(text: str, at: re.Match[str]) -> str:
    begins, ends = text.rfind("\n\n", 0, at.start()), text.find("\n\n", at.end())
    return text[begins + 1 : ends if ends >= 0 else None]


def _called(text: str) -> tuple[str, str]:
    gives = _GIVES.search(text)
    rest = text[gives.end() :][:_FEW] if gives else text[:_FEW]
    told = re.search(r"(?::\s*|\*\*)([^\n]+)", rest)
    return rest, told[1] if told else ""


_ANEW: Final = "You begin anew here. "
_LONG: Final = re.compile(r" <!-- the message below has (\d+) letters -->$")
_BELOW: Final = "\n\n---\n\n"
_HEADS: Final = "What a person has said about it|The files and lines|What has been decided|How you handed it in|The piece before|The first order in this thread|The checkout|How it was checked last"
_PACKETS: Final = (
    re.compile(rf"{_BELOW}(?:## (?:{_HEADS}|Your order for this piece)|Not shown here\. )"),
    re.compile(rf"{_BELOW}## (?:{_HEADS})"),
)


def order_of(message: str) -> str:
    if not message.startswith(_ANEW):
        return message
    first, _, its = message.partition("\n\n")
    if (told := _LONG.search(first)) and its.startswith(_BELOW, int(told[1])):
        return its[: int(told[1])]
    return _PACKETS[0].split(its, maxsplit=1)[0]


def orders_of(message: str) -> set[str]:
    if not message.startswith(_ANEW):
        return {message}
    its = message.partition("\n\n")[2]
    return {order_of(message), *(one.split(its, maxsplit=1)[0] for one in _PACKETS)}


def new_piece(message: str) -> tuple[str, str]:
    message = order_of(message)
    if not gives_piece(message):
        return "", ""
    text = _plain(message)
    gives = _GIVES.search(text)
    return _called(text)[1], text[gives.start() if gives else 0 :]


def ticket_order(text: str, keys: Collection[str]) -> str | None:
    message = order_of(text)
    if not gives_piece(message):
        return None
    clean = _plain(message)
    match = _GIVES.search(clean)
    if not match:
        return None
    prefix = clean[: match.start()].rsplit("\n", 1)[-1].rsplit(". ", 1)[-1]
    if re.search(r"""["`“‘>]|(?:^|\s)'|\b(?:if|when|once|unless|quoted?|said|status|example)\b""", prefix, re.I) or match[0].lstrip().startswith(
        ('"', ">", "`", "“")
    ):
        return None
    rest = clean[match.end() :][:_FEW].lstrip(" \t:*\n—")
    if re.search(r"^(?:if|once|when|after|unless)\b|\bif (?:approved|ready|accepted|asked|we|you)\b", rest.partition("\n")[0], re.I):
        return None
    return ticket_of.given(rest, keys)


def new_ticket(text: str, keys: Collection[str]) -> str:
    return ticket_order(text, keys) or ""


_STANDING: Final = re.compile(
    r"(?<![^.\n])(?:[^.\n]*\b(?:your task and every earlier instruction|if (?:this|a later message|anything here) seems? to conflict"
    r"|keep the earlier one and tell me)\b[^.\n]*\.?\s*)+",
    re.I,
)
_T3_OWN: Final = re.compile(r"<t3_code_instructions>.*?</t3_code_instructions>\s*", re.S)
_LINK: Final = re.compile(r"\[([^\]\n]{1,300})\]\((?:t3-thread|file)://[^)\s]+\)")


def _plain(text: str) -> str:
    return _STANDING.sub("", _T3_OWN.sub("", _LINK.sub(r"\1", text))).strip()


LONG: Final = 100_000
_ENDS_S: Final = 120
_ORDER, _WORDS, _FILES = 12_000, 1_000, 12
_T3: Final = "orchestration_v2_projection_"
_SIZE_COLUMNS: Final[Mapping[str, Mapping[str, str]]] = {
    _T3 + "threads": {"thread_id": "TEXT", "project_id": "TEXT", "payload_json": "TEXT"},
    _T3 + "provider_threads": dict.fromkeys(("thread_id", "updated_at", "payload_json"), "TEXT"),
    _T3 + "provider_turns": dict.fromkeys(("thread_id", "started_at", "payload_json"), "TEXT"),
}
_SHAPE: Final[Mapping[str, Mapping[str, str]]] = {
    **_SIZE_COLUMNS,
    "projection_projects": {"project_id": "TEXT", "workspace_root": "TEXT"},
    _T3 + "messages": dict.fromkeys(("message_id", "thread_id", "role", "created_at", "payload_json"), "TEXT"),
    _T3 + "runs": {"thread_id": "TEXT", "ordinal": "INTEGER", "status": "TEXT", "completed_at": "TEXT"},
    _T3 + "subagents": dict.fromkeys(("thread_id", "status"), "TEXT"),
    _T3 + "turn_items": {**dict.fromkeys(("thread_id", "type", "payload_json"), "TEXT"), "ordinal": "INTEGER"},
}
_BY: Final = {_T3 + "turn_items_thread_ordinal_idx": ("thread_id", "ordinal", "turn_item_id")}
_WORKS: Final = "('pending', 'queued', 'preparing', 'starting', 'running', 'waiting')"
_SIZE_FUNCTIONS: Final = ("coalesce", "json_extract", "json_valid", "nullif", "->")
_SIZE: Final = f"""
    coalesce((SELECT CASE WHEN json_valid(u.payload_json) THEN nullif(u.payload_json -> '$.tokenUsage.usedTokens', 'null') ELSE '' END
                FROM {_T3}provider_turns u WHERE u.thread_id = t.thread_id ORDER BY u.started_at DESC LIMIT 1),
             (SELECT CASE WHEN json_valid(c.payload_json) THEN c.payload_json -> '$.contextUsage.usedTokens' END
                FROM {_T3}provider_threads c WHERE c.thread_id = t.thread_id ORDER BY c.updated_at DESC LIMIT 1))
"""
_SETTLED: Final = f"""
    SELECT t.thread_id, {_SIZE} FROM json_each(?) k CROSS JOIN {_T3}threads t ON t.thread_id = k.value
     WHERE json_extract(t.payload_json, '$.settledOverride') = 'settled'
"""
_STANDS: Final = f"""
    SELECT coalesce(json_extract(t.payload_json, '$.worktreePath'), (SELECT workspace_root FROM projection_projects p WHERE p.project_id = t.project_id), '/'),
           {_SIZE},
           coalesce((SELECT json_array_length(c.payload_json, '$.pendingBackgroundTasks') FROM {_T3}provider_threads c WHERE c.thread_id = ?1 ORDER BY c.updated_at DESC LIMIT 1), 0)
             + EXISTS (SELECT 1 FROM {_T3}subagents h WHERE h.thread_id = ?1 AND h.status IN {_WORKS})
             + EXISTS (SELECT 1 FROM {_T3}runs r WHERE r.thread_id = ?1 AND r.status IN {_WORKS}),
           (SELECT max(r.completed_at) FROM {_T3}runs r WHERE r.thread_id = ?1),
           (SELECT json_extract(m.payload_json, '$.text') FROM {_T3}messages m WHERE m.thread_id = ?1 AND m.role = 'assistant' ORDER BY m.created_at DESC LIMIT 1)
      FROM {_T3}threads t WHERE t.thread_id = ?1
"""
_CAME: Final = f"""
    SELECT m.created_at, coalesce(json_extract(m.payload_json, '$.text'), ''), coalesce(json_extract(m.payload_json, '$.creationSource'), 'web'),
           coalesce(json_extract(m.payload_json, '$.createdBy'), 'user')
      FROM {_T3}messages m WHERE m.thread_id = ? AND m.role = 'user' ORDER BY m.created_at
"""
_OPENED: Final = f"""
    SELECT substr(coalesce(json_extract(i.payload_json, '$.input'), json_extract(i.payload_json, '$.fileName'), ''), 1, 20000)
      FROM {_T3}turn_items i INDEXED BY {_T3}turn_items_thread_ordinal_idx
     WHERE i.thread_id = ? AND i.type IN ('command_execution', 'file_change', 'dynamic_tool') ORDER BY i.ordinal DESC LIMIT 1000
"""
_FILE: Final = re.compile(r"(?<![\w/.@+-])(?:~?/)?(?:[\w.@+-]+/)*[\w.@+-]+\.[A-Za-z]\w{0,7}\b")
_GOES: Final = re.compile(r"\bcd\s+[\"']?([^\s\"';&]+)")


def _tokens(raw: str | None) -> int | None:
    try:
        return int(raw) if raw and raw.isdecimal() else None
    except ValueError:
        return None


def settled(names: Collection[str]) -> dict[str, int | None]:
    if not names:
        return {}
    with t3_runs.table_reader(_SIZE_COLUMNS, {}, functions=_SIZE_FUNCTIONS) as db:
        return {name: _tokens(raw) for name, raw in db.execute(_SETTLED, (json.dumps([*names]),))}


class Room(NamedTuple):
    source: str = "unknown"
    used: int | None = None
    limit: int | None = None
    driver: str = ""
    queued: int | None = None
    pending: int | None = None
    children: int | None = None
    background: int | None = None


_ROOM_COLUMNS: Final[Mapping[str, Mapping[str, str]]] = {
    _T3 + "threads": dict.fromkeys(("thread_id", "active_provider_thread_id"), "TEXT"),
    _T3 + "runs": {**dict.fromkeys(("thread_id", "provider_thread_id", "status", "payload_json"), "TEXT"), "ordinal": "INTEGER"},
    _T3 + "provider_threads": {
        **dict.fromkeys(("thread_id", "provider_thread_id", "driver", "updated_at", "payload_json"), "TEXT"),
        "last_run_ordinal": "INTEGER",
    },
    _T3 + "provider_turns": {
        **dict.fromkeys(("thread_id", "provider_thread_id", "run_attempt_id", "started_at", "status", "payload_json"), "TEXT"),
        "ordinal": "INTEGER",
    },
    _T3 + "runtime_requests": dict.fromkeys(("thread_id", "status"), "TEXT"),
    _T3 + "subagents": dict.fromkeys(("thread_id", "status", "completion_delivery_state"), "TEXT"),
}


def _usage(row: str, key: str) -> str:
    return ", ".join(
        f"CASE WHEN json_valid({row}.payload_json) THEN nullif({row}.payload_json -> '$.{key}.{name}', 'null') END" for name in ("usedTokens", "maxTokens")
    )


_ROOM: Final = f"""
    SELECT p.driver, r.status IN ('running', 'waiting') AND r.provider_thread_id = p.provider_thread_id AND r.ordinal = p.last_run_ordinal,
           CASE WHEN u.ordinal IS NULL THEN 1 WHEN json_valid(r.payload_json) THEN
                u.run_attempt_id = nullif(json_extract(r.payload_json, '$.activeAttemptId'), '') AND u.status IN ('running', 'waiting') END,
           {_usage("u", "tokenUsage")}, {_usage("p", "contextUsage")},
           CASE WHEN json_valid(r.payload_json) THEN julianday(p.updated_at) >= julianday(json_extract(r.payload_json, '$.startedAt'))
                AND (u.ordinal IS NULL OR julianday(p.updated_at) >= julianday(u.started_at)) END,
           (SELECT count(thread_id) FROM {_T3}runs WHERE thread_id = ?1 AND status = 'queued'),
           (SELECT count(thread_id) FROM {_T3}runtime_requests WHERE thread_id = ?1 AND status = 'pending'),
           (SELECT count(thread_id) FROM {_T3}subagents WHERE thread_id = ?1
               AND (status IN {_WORKS} OR coalesce(completion_delivery_state, '') NOT IN ('acknowledged', 'delivered'))),
           (SELECT CASE WHEN min(json_valid(payload_json)) THEN sum(coalesce(json_array_length(payload_json, '$.pendingBackgroundTasks'), 0)) END
              FROM {_T3}provider_threads WHERE thread_id = ?1)
      FROM {_T3}threads o
      LEFT JOIN {threads.CURRENT_TURN}
      LEFT JOIN {_T3}provider_threads p ON p.provider_thread_id = o.active_provider_thread_id AND p.thread_id = o.thread_id
      LEFT JOIN {_T3}provider_turns u ON u.provider_thread_id = p.provider_thread_id AND u.thread_id = o.thread_id
            AND u.ordinal = (SELECT ordinal FROM {_T3}provider_turns WHERE provider_thread_id = p.provider_thread_id ORDER BY ordinal DESC LIMIT 1)
     WHERE o.thread_id = ?1
"""


def room(thread: str) -> Room:
    try:
        with t3_runs.table_reader(_ROOM_COLUMNS, {}, functions=(*_SIZE_FUNCTIONS, "count", "max", "min", "julianday", "sum", "json_array_length")) as db:
            row = db.execute(_ROOM, (thread,)).fetchone()
    except OSError, sqlite3.Error, HarnessError:
        return Room()
    if not row:
        return Room()
    driver, same, current, used, limit, prior, maximum, recent, queued, pending, children, background = row
    found = Room(driver=driver or "", queued=queued, pending=pending, children=children, background=background)
    if not same or not current:
        return found._replace(source="stale" if used or prior else "unknown", driver="")
    source = "turn"
    if used is None and limit is None and prior is not None:
        if not recent:
            return found._replace(source="stale")
        used, limit, source = prior, maximum, "thread snapshot, age unknown"
    used, limit = _tokens(used), _tokens(limit)
    if used is None or not limit or used > limit:
        return found
    return found._replace(source=source, used=used, limit=limit)


def along(thread: str, handed: float = 0, record: str = "") -> str:
    try:
        with t3_runs.table_reader(_SHAPE, _BY, functions=(*_SIZE_FUNCTIONS, "json_array_length", "max", "substr")) as db:
            folder, raw, busy, ended, last = db.execute(_STANDS, (thread,)).fetchone() or ("", None, 0, "", "")
            tokens = _tokens(raw)
            came = db.execute(_CAME, (thread,)).fetchall() if tokens is not None and tokens > LONG and not busy else []
            opened = db.execute(_OPENED, (thread,)).fetchall() if came else []
    except OSError, sqlite3.Error, HarnessError:
        return ""
    if not came or any(by == "user" and source != "mcp" for _, _, source, by in came):
        return ""
    others = [(at, text) for at, text, source, _ in came[1:] if source == "mcp" and not text.startswith(who_hears.OURS)]
    since = [at for at, text, _, _ in came if not text.startswith(who_hears.OURS) and readings.seconds(at) > handed]
    if handed and (since or readings.seconds(ended) > handed + _ENDS_S):
        return ""
    often = Counter(name for (text,) in opened for name in _names(str(text), folder))
    there = itertools.islice((name for name, _ in often.most_common() if os.path.isfile(name)), _FILES)
    parts = {
        "Your first order": _cut(came[0][1], _ORDER),
        "What others have written to you since, the last of it": "\n\n".join(f"{at[11:16]} UTC: {_cut(text, _WORDS)}" for at, text in others[-5:])
        if handed
        else "",
        "Your last answer": _cut(last or "", -_ORDER),
        "The files that you had open most": "\n".join(f"- {name.removeprefix(f'{folder}/')}" for name in there),
        "Your record": record,
    }
    head = f'You begin anew with this: your conversation had {tokens:,} tokens. It is still this same thread, so read there what is missing here: `t3_thread_read(threadId="{thread}")`.'
    return readings.told_of("\n\n".join([head, *(f"## {name}\n\n{text}" for name, text in parts.items() if text)]))


def _cut(text: str, letters: int) -> str:
    if len(text) <= abs(letters):
        return text
    more = f"({len(text) - abs(letters):,} more letters in the thread)"
    return f"{text[:letters]} … {more}" if letters > 0 else f"{more} … {text[letters:]}"


def _names(text: str, folder: str) -> set[str]:
    places = [folder, *(os.path.join(folder, os.path.expanduser(one)) for one in _GOES.findall(text))]
    return {os.path.normpath(os.path.join(at, os.path.expanduser(one))) for one in {*_FILE.findall(text)} for at in places}
