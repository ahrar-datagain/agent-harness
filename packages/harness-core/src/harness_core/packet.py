"""What a message says that gives a helper its next piece: that it does, what it calls the piece, its ticket and the order. And what goes
along when a conversation that is too long begins anew with a verdict or the next round of a reader (`along`).

Until 29 December 2026 the harness put a packet around such a message. It still lies in T3 like that, and `order_of` takes the order out."""

import itertools
import os
import re
import sqlite3
from collections import Counter
from collections.abc import Collection, Mapping
from typing import Final

from harness_core import readings, t3_runs, ticket_of, who_hears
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
"""It only says what comes afterwards. The piece at hand goes on."""
_FEW: Final = 700
"""How a message begins says what it is. What it quotes further down doesn't."""


def gives_piece(text: str) -> bool:
    """Whether this message gives a new piece, by how it begins."""
    top = _plain(text)[:_FEW]
    its = _GIVES.search(top)
    return bool(its and not _LATER.search(_paragraph(top, its)) and not readings.marked(top[: its.end()]))  # fmt: skip


def _paragraph(text: str, at: re.Match[str]) -> str:
    """The one in which it stands. What comes after it can speak of anything."""
    begins, ends = text.rfind("\n\n", 0, at.start()), text.find("\n\n", at.end())
    return text[begins + 1 : ends if ends >= 0 else None]


def _called(text: str) -> tuple[str, str]:
    """What an order says after it has said that it gives a piece, and in it what stands after a colon or in bold. An order can speak
    of another piece before it comes to that."""
    gives = _GIVES.search(text)
    rest = text[gives.end() :][:_FEW] if gives else text[:_FEW]
    told = re.search(r"(?::\s*|\*\*)([^\n]+)", rest)
    return rest, told[1] if told else ""


_ANEW: Final = "You begin anew here. "
_LONG: Final = re.compile(r" <!-- the message below has (\d+) letters -->$")
"""At the end of our own first line. A message can have every line of a packet in it, also a whole one that it quotes or goes on with. So
nothing in it can say where it ends, and only this does."""
_BELOW: Final = "\n\n---\n\n"
"""Between the message and its packet."""
_HEADS: Final = "What a person has said about it|The files and lines|What has been decided|How you handed it in|The piece before|The first order in this thread|The checkout|How it was checked last"
_PACKETS: Final = (
    re.compile(
        rf"{_BELOW}(?:## (?:{_HEADS}|Your order for this piece)|Not shown here\. )"
    ),
    re.compile(rf"{_BELOW}## (?:{_HEADS})"),
)
"""How a packet begins for each version that was live before its length stood in our first line, the newest first. Such a version can still
run on another machine, and what it has built still lies in T3. So one of `_HEADS` always comes first."""


def order_of(message: str) -> str:
    """What somebody has written, word for word, without the packet that we have put around it. If somebody has changed it in T3's queue,
    or a version before has sent it, it ends where the packet begins."""
    if not message.startswith(_ANEW):
        return message
    first, _, its = message.partition("\n\n")
    if (told := _LONG.search(first)) and its.startswith(_BELOW, int(told[1])):
        return its[: int(told[1])]
    return _PACKETS[0].split(its, maxsplit=1)[0]


def orders_of(message: str) -> set[str]:
    """As `order_of`, and also what each version before takes for it: whoever sends it again from a machine that isn't updated yet has
    kept that. An order with the body of a packet in it ends there at the first heading that this version knows."""
    if not message.startswith(_ANEW):
        return {message}
    its = message.partition("\n\n")[2]
    return {order_of(message), *(one.split(its, maxsplit=1)[0] for one in _PACKETS)}


def new_piece(message: str) -> tuple[str, str]:
    """What a message that gives a new piece calls it, and the order from there on, without the packet that stands around it."""
    message = order_of(message)
    if not gives_piece(message):
        return "", ""
    text = _plain(message)
    gives = _GIVES.search(text)
    return _called(text)[1], text[gives.start() if gives else 0 :]


def new_ticket(text: str, keys: Collection[str]) -> str:
    """The ticket of the new piece that an order gives, of the projects with these `keys`. Empty if it names none, or several where
    none of them stands out."""
    rest, told = _called(_plain(text))
    for part in (told, rest):
        named = [one for one in dict.fromkeys(ticket_of.KEY.findall(part)) if one.rpartition("-")[0] in keys]  # fmt: skip
        if named and (part is told or len(named) == 1):
            return named[0]
    return ""


_STANDING: Final = re.compile(
    r"(?<![^.\n])(?:[^.\n]*\b(?:your task and every earlier instruction|if (?:this|a later message|anything here) seems? to conflict"
    r"|keep the earlier one and tell me)\b[^.\n]*\.?\s*)+",
    re.I,
)
"""It only begins where a sentence does. Tried at each letter, one paragraph of 16,000 letters took seven seconds."""
_T3_OWN: Final = re.compile(
    r"<t3_code_instructions>.*?</t3_code_instructions>\s*", re.S
)
_LINK: Final = re.compile(r"\[([^\]\n]{1,300})\]\((?:t3-thread|file)://[^)\s]+\)")


def _plain(text: str) -> str:
    """What was said, without what stands in every message."""
    return _STANDING.sub("", _T3_OWN.sub("", _LINK.sub(r"\1", text))).strip()


LONG: Final = 100_000
_ENDS_S: Final = 120
"""A turn that goes on for longer than this after its hand-in has begun something else."""
_ORDER, _WORDS, _FILES = 12_000, 1_000, 12
_T3: Final = "orchestration_v2_projection_"
_SHAPE: Final[Mapping[str, Mapping[str, str]]] = {
    _T3 + "threads": {"thread_id": "TEXT", "project_id": "TEXT", "payload_json": "TEXT"},
    "projection_projects": {"project_id": "TEXT", "workspace_root": "TEXT"},
    _T3 + "messages": dict.fromkeys(("message_id", "thread_id", "role", "created_at", "payload_json"), "TEXT"),
    _T3 + "runs": {"thread_id": "TEXT", "ordinal": "INTEGER", "status": "TEXT", "completed_at": "TEXT"},
    _T3 + "provider_threads": dict.fromkeys(("thread_id", "updated_at", "payload_json"), "TEXT"),
    _T3 + "provider_turns": dict.fromkeys(("thread_id", "started_at", "payload_json"), "TEXT"),
    _T3 + "subagents": dict.fromkeys(("thread_id", "status"), "TEXT"),
    _T3 + "turn_items": {**dict.fromkeys(("thread_id", "type", "payload_json"), "TEXT"), "ordinal": "INTEGER"},
}  # fmt: skip
_BY: Final = {
    _T3 + "turn_items_thread_ordinal_idx": ("thread_id", "ordinal", "turn_item_id")
}
_WORKS: Final = "('pending', 'queued', 'preparing', 'starting', 'running', 'waiting')"
_STANDS: Final = f"""
    SELECT coalesce(json_extract(t.payload_json, '$.worktreePath'), (SELECT workspace_root FROM projection_projects p WHERE p.project_id = t.project_id), '/'),
           coalesce((SELECT json_extract(u.payload_json, '$.tokenUsage.usedTokens') FROM {_T3}provider_turns u WHERE u.thread_id = ?1 ORDER BY u.started_at DESC LIMIT 1),
                    (SELECT json_extract(c.payload_json, '$.contextUsage.usedTokens') FROM {_T3}provider_threads c WHERE c.thread_id = ?1 ORDER BY c.updated_at DESC LIMIT 1), 0),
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
    SELECT substr(coalesce(json_extract(payload_json, '$.input'), json_extract(payload_json, '$.fileName'), ''), 1, 4000)
      FROM (SELECT type, payload_json FROM {_T3}turn_items INDEXED BY {_T3}turn_items_thread_ordinal_idx WHERE thread_id = ? ORDER BY ordinal DESC LIMIT 1000)
     WHERE type IN ('command_execution', 'file_change', 'dynamic_tool')
"""
"""Its last steps. All 13,000 of a long thread took eight seconds, and the first of them are about something else by now."""
_FILE: Final = re.compile(r"(?<![\w/.-])(?:~?/)?(?:[\w.@+-]+/)*[\w.@+-]+\.[A-Za-z]\w{0,7}\b")  # fmt: skip
_GOES: Final = re.compile(r"\bcd\s+[\"']?([^\s\"';&]+)")


def along(thread: str, handed: float = 0, record: str = "") -> str:
    """What goes along if the conversation of this thread is too long to go on with. Empty if it goes on, also if nobody can say how long
    it is. A writer has `handed` something in: then nobody may have written since, and nothing else may have been begun."""
    try:
        with t3_runs.table_reader(_SHAPE, _BY, functions=("coalesce", "json_array_length", "json_extract", "max", "substr")) as db:  # fmt: skip
            folder, tokens, busy, ended, last = db.execute(_STANDS, (thread,)).fetchone() or ("", 0, 0, "", "")  # fmt: skip
            came = db.execute(_CAME, (thread,)).fetchall() if tokens > LONG and not busy else []  # fmt: skip
            opened = db.execute(_OPENED, (thread,)).fetchall() if came else []
    except OSError, sqlite3.Error, HarnessError:
        return ""
    if not came or any(by == "user" and source != "mcp" for _, _, source, by in came):
        return ""
    others = [(at, text) for at, text, source, _ in came[1:] if source == "mcp" and not text.startswith(who_hears.OURS)]  # fmt: skip
    since = [at for at, text, _, _ in came if not text.startswith(who_hears.OURS) and readings.seconds(at) > handed]  # fmt: skip
    if handed and (since or readings.seconds(ended) > handed + _ENDS_S):
        return ""
    often = Counter(name for (text,) in opened for name in _names(str(text), folder))
    there = itertools.islice((name for name, _ in often.most_common() if os.path.isfile(name)), _FILES)  # fmt: skip
    parts = {
        "Your first order": _cut(came[0][1], _ORDER),
        "What others have written to you since, the last of it": "\n\n".join(f"{at[11:16]} UTC: {_cut(text, _WORDS)}" for at, text in others[-5:]) if handed else "",
        "Your last answer": _cut(last or "", -_ORDER),
        "The files that you had open most": "\n".join(f"- {name.removeprefix(f'{folder}/')}" for name in there),
        "Your record": record,
    }  # fmt: skip
    head = f'You begin anew with this: your conversation had {tokens:,} tokens. It is still this same thread, so read there what is missing here: `t3_thread_read(threadId="{thread}")`.'
    return readings.told_of("\n\n".join([head, *(f"## {name}\n\n{text}" for name, text in parts.items() if text)]))  # fmt: skip


def _cut(text: str, letters: int) -> str:
    """Its beginning, or with a number below 0 its end: a reader's verdict stands there."""
    if len(text) <= abs(letters):
        return text
    more = f"({len(text) - abs(letters):,} more letters in the thread)"
    return f"{text[:letters]} … {more}" if letters > 0 else f"{more} … {text[letters:]}"


def _names(text: str, folder: str) -> set[str]:
    """The files that a command may mean, seen from each folder that it goes to. Nobody has looked yet whether they are there."""
    places = [folder, *(os.path.join(folder, os.path.expanduser(one)) for one in _GOES.findall(text))]  # fmt: skip
    return {os.path.normpath(os.path.join(at, os.path.expanduser(one))) for one in {*_FILE.findall(text)} for at in places}  # fmt: skip
