"""Work begins with a small conversation: whether a helper begins anew in its own thread, with what in its hands, and what it cost.

It happens at two moments and at no other. A lead gives a new piece to a helper whose conversation is long already, or a reader's
findings come back after the hand-in. Then T3 begins a new conversation in the same thread, and with the order the helper gets a
packet of at most 3,000 words. A program puts it together from what is there: T3, the desk, the readings and Git.

There are two doors. A message that an agent sends is changed before it goes out (`before_send`), so there is one message, with its
task at T3 as ever. If the reader is the writer's own child, T3 itself brings the answer, so ours goes out at the reader's last hook,
before T3 does it (`at_end`). Whatever goes wrong, the message goes as it was, or T3 brings the answer as always.

It is on for every second piece (`halves`). Each time is one row, without a word of what anybody has said. `docs/compact.md` has the rest.
"""

import json
import re
import sqlite3
import threading
import time
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, NamedTuple

from harness_core import (
    desk,
    halves,
    migration_view,
    parity,
    paths,
    readings,
    t3_runs,
    threads,
    ticket_of,
)
from harness_core.errors import HarnessError

type Row = dict[str, Any]

SEND: Final = "t3_thread_send"
LONG: Final = 100_000
"""From so many tokens on a conversation is long. A new piece in a shorter one goes on in it."""
WORDS: Final = 3_000
NEW: Final = "new piece"
FOUND: Final = "findings"
PART: Final = "packet"
LATE: Final = "too late for T3"
KEPT_S: Final = 90 * 86_400
OVER_S: Final = 86_400
"""If nothing has happened for a piece for so long after its last turn, it counts as ended."""
BRINGS_S: Final = {"codex": 3.4}
"""So long the last hook of a reader is held at most, and `HOLDS_S` for the others. The sign-in at T3 takes 2 seconds, or 5 on a busy
machine, the packet 1 beside it, the message 0.4. In Codex a person has approved 5 for all of it, so there it can be too late."""
HOLDS_S: Final = 11.0

# ---- What T3 knows of a helper ------------------------------------------------------------------------------------------

_T3: Final = "orchestration_v2_projection_"
_THREADS, _MESSAGES, _RUNS = _T3 + "threads", _T3 + "messages", _T3 + "runs"
_TALKS, _TURNS = _T3 + "provider_threads", _T3 + "provider_turns"
_ITEMS, _CHILDREN = _T3 + "turn_items", _T3 + "subagents"
_PROJECTS: Final = "projection_projects"


def _texts(*names: str) -> dict[str, str]:
    return dict.fromkeys(names, "TEXT")


_COLUMNS: Final[dict[str, Mapping[str, str]]] = {
    _THREADS: _texts("thread_id", "project_id", "title", "archived_at", "deleted_at", "created_at", "payload_json"),
    _MESSAGES: _texts("message_id", "thread_id", "role", "created_at", "updated_at", "payload_json"),
    _RUNS: _texts("run_id", "thread_id", "status", "requested_at", "completed_at", "payload_json") | {"ordinal": "INTEGER"},
    _TALKS: _texts("thread_id", "driver", "updated_at", "payload_json"),
    _TURNS: _texts("thread_id", "started_at", "payload_json"),
    _ITEMS: _texts("thread_id", "run_id", "type", "status", "payload_json") | {"ordinal": "INTEGER"},
    _CHILDREN: _texts("subagent_id", "thread_id", "child_thread_id", "origin", "status", "started_at", "payload_json"),
    _PROJECTS: _texts("project_id", "title"),
}  # fmt: skip
_INDEXES: Final = {
    _MESSAGES + "_latest_user_idx": ("thread_id", "updated_at", "message_id"),
    _MESSAGES + "_thread_created_idx": ("thread_id", "created_at", "message_id"),
    _RUNS + "_thread_ordinal_idx": ("thread_id", "ordinal"),
    _ITEMS + "_run_ordinal_idx": ("run_id", "ordinal"),
    _CHILDREN + "_thread_idx": ("thread_id", "started_at", "subagent_id"),
}
_FUNCTIONS: Final = (
    *("coalesce", "count", "json_extract", "json_valid", "json_array_length"),
    *("instr", "length", "max", "substr", "sum"),
)


def _json(row: str, *names: str) -> str:
    wanted = ", ".join(f"'$.{name}'" for name in names)
    return f"CASE WHEN json_valid({row}.payload_json) THEN json_extract({row}.payload_json, {wanted}) END"


_OF: Final = f"""
    SELECT t.title, p.title, t.created_at, {_json("t", "lineage.parentThreadId", "lineage.relationshipToParent", "worktreePath", "handoff.state", "settledOverride")}
      FROM {_THREADS} t LEFT JOIN {_PROJECTS} p ON p.project_id = t.project_id
     WHERE t.thread_id = ? AND t.archived_at IS NULL AND t.deleted_at IS NULL
"""
# Stricter than `words.TYPED`, which leaves out answers on cards and what a schedule brings: here a mistake would take a person's own
# conversation away. What came with a thread from another machine stands there as a person's, and nobody can say whose it is.
_PERSON: Final = f"""
    SELECT 1 FROM {_MESSAGES} m INDEXED BY {_MESSAGES}_latest_user_idx
     WHERE m.thread_id = ? AND m.role = 'user'
       AND NOT (json_valid(m.payload_json) AND (coalesce({_json("m", "createdBy")}, 'user') <> 'user'
                                                OR coalesce({_json("m", "creationSource")}, 'web') = 'mcp')) LIMIT 1
"""
_LAST: Final = f"""
    SELECT r.status, r.requested_at, {_json("r", "providerInstanceId")} FROM {_RUNS} r INDEXED BY {_RUNS}_thread_ordinal_idx
     WHERE r.thread_id = ? AND {threads.began("r")} ORDER BY r.ordinal DESC LIMIT 1
"""
_OPEN: Final = f"""
    SELECT 1 FROM {_RUNS} r INDEXED BY {_RUNS}_thread_ordinal_idx
     WHERE r.thread_id = ? AND r.status IN ('queued', 'preparing', 'starting', 'running', 'waiting') LIMIT 1
"""
_TALK: Final = f"""
    SELECT {_json("p", "contextUsage.usedTokens", "pendingBackgroundTasks")} FROM {_TALKS} p
     WHERE p.thread_id = ? ORDER BY p.updated_at DESC LIMIT 1
"""
_TURN: Final = f"""
    SELECT {_json("u", "tokenUsage.usedTokens")} FROM {_TURNS} u WHERE u.thread_id = ? ORDER BY u.started_at DESC LIMIT 1
"""
_AT_WORK: Final = f"""
    SELECT 1 FROM {_CHILDREN} c INDEXED BY {_CHILDREN}_thread_idx
     WHERE c.thread_id = ?1 AND c.status IN ('pending', 'starting', 'running', 'waiting') AND coalesce(c.child_thread_id, '') <> ?2
     LIMIT 1
"""
_FIRST: Final = f"""
    SELECT m.updated_at, {_json("m", "text")} FROM {_MESSAGES} m INDEXED BY {_MESSAGES}_latest_user_idx
     WHERE m.thread_id = ? AND m.role = 'user' ORDER BY m.updated_at, m.message_id LIMIT 1
"""


class Helper(NamedTuple):
    """One thread of this machine that an agent has begun. `tokens` is None if nobody can say how long its conversation is."""

    thread: str
    title: str
    project: str
    parent: str
    child: bool
    folder: str
    began: str
    provider: str
    tokens: int | None


def _reader() -> Any:
    return t3_runs.table_reader(_COLUMNS, _INDEXES, functions=_FUNCTIONS)


def _rests(db: sqlite3.Connection, thread: str, but: str = "") -> Helper | None:
    """The helper, if it can begin anew right now. None for a thread to which a person has ever written, for one that works, waits or
    has something running in the background, and for one that has ended otherwise than by itself. `but` is a child that is just
    ending."""
    row = db.execute(_OF, (thread,)).fetchone()
    if not row or db.execute(_PERSON, (thread,)).fetchone():
        return None
    title, project, began, more = row
    parent, how, folder, moved, settled = json.loads(more or "[null,null,null,null,null]")  # fmt: skip
    last = db.execute(_LAST, (thread,)).fetchone()
    if moved == "departed" or not last or last[0] != "completed":
        return None
    if settled == "settled" and how != "subagent":
        # Somebody has put it away. T3 does that with each child by itself.
        return None
    if db.execute(_OPEN, (thread,)).fetchone() or db.execute(_AT_WORK, (thread, but)).fetchone():  # fmt: skip
        return None
    used, behind = json.loads((db.execute(_TALK, (thread,)).fetchone() or ("[null,null]",))[0] or "[null,null]")  # fmt: skip
    if behind:
        return None
    if used is None:
        used = (db.execute(_TURN, (thread,)).fetchone() or (None,))[0]
    return Helper(
        thread, title or "", project or "", parent or "", how == "subagent", folder or "",
        began or "", last[2] or "", used if type(used) is int else None,
    )  # fmt: skip


# ---- Which moment it is, and which piece --------------------------------------------------------------------------------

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
_READ: Final = re.compile(
    r"\bVERDICT\b|\bfix round\b|\bREFUTED\b"
    r"|\b(?:reader|reviewer|review|reading|evaluator)\b[^\n]{0,80}\b(?:says?|said|finds?|found|findings?|has \w+|no|not|FIX)\b",
    re.I,
)
_WEIGHED: Final = re.compile(
    r"\b(?:CRITICAL|HIGH|MEDIUM|LOW)\b|\bREFUTED\b|\bVERDICT\b[^\n]{0,60}\bFIX\b"
)
_GO: Final = re.compile(r"\bVERDICT [0-9a-f]{8} GO\b")
_LARGE: Final = 4 << 20
"""Of a larger file only the size is said. Its lines aren't counted while somebody waits."""
_FEW: Final = 700
"""How a message begins says what it is. What it quotes further down doesn't."""


def moment(text: str) -> str:
    """Which of the two moments a message to a helper is, by how it begins. Empty for everything else."""
    top = _plain(text)[:_FEW]
    if (gives := _GIVES.search(top)) and not _LATER.search(_paragraph(top, gives)):
        return NEW if not readings.marked(top[: gives.end()]) else ""
    if _READ.search(top) and _WEIGHED.search(text) and not _GO.search(text):
        return FOUND
    return ""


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


def new_piece(message: str) -> tuple[str, str]:
    """What a message that gives a new piece calls it, and the order from there on, without the packet that stands around it."""
    if message.startswith(_ANEW):
        message = message.partition("\n\n")[2].partition(f"{_BELOW}## ")[0]
    if moment(message) != NEW:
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


def _named(text: str) -> str:
    """What the piece is called that an order gives: its ticket, or else the words with which it is named."""
    rest, told = _called(text)
    if ticket := ticket_of.KEY.search(told) or ticket_of.KEY.search(rest):
        return ticket[0]
    return threads.one_line(re.split(r"[.\n]", rest.strip(" *:,·-\n"))[0], 60)


class Piece(NamedTuple):
    """The piece at hand, and since when: by the order that began it, or since the thread is there."""

    name: str
    since: str


def _at_hand(state: Path, who: Helper) -> Piece:
    with _rows(state) as db:
        ask = "SELECT piece, at FROM packets WHERE thread = ? AND moment = ? ORDER BY at DESC LIMIT 1"
        row = db.execute(ask, (who.thread, NEW)).fetchone() if db else None
    if row:
        return Piece(row[0], _iso(row[1]))
    # Its first piece. The name on the desk is the helper's own, and the title that of whoever began it.
    line = _line(state, who.thread)
    of = ticket_of.of(state, who.thread)
    ticket = ticket_of.KEY.search(f"{line.get('unit', '')} {who.title}")
    known = of.ticket if of.ticket and not of.helps else ticket[0] if ticket else ""
    return Piece(known or str(line.get("unit") or desk.unit_of(who.title)), who.began)


def _line(state: Path, thread: str) -> Row:
    """What a thread has said last on the desk."""
    with migration_view.opened(desk.store(state)) as db:
        ask = """SELECT unit, lead, ready, text, unchecked, branch, tip, file, at, asked, seen, different
                   FROM desk_lines WHERE thread = ? ORDER BY at DESC LIMIT 1"""
        row = db.execute(ask, (thread,)).fetchone() if db else None
    names = ("unit", "lead", "ready", "text", "unchecked", "branch", "tip", "file", "at", "asked", "seen", "different")  # fmt: skip
    return dict(zip(names, row, strict=True)) if row else {}


def _handed(state: Path, who: Helper, since: str) -> Row | None:
    """What the helper has said about the piece at hand, if it has handed it in. A child that has never said anything on the desk has
    handed in with the end of its task. None if it has not."""
    if not (line := _line(state, who.thread)):
        return {} if who.child else None
    return line if line["ready"] and line["at"] >= _seconds(since) - 1 else None


# ---- The rows -----------------------------------------------------------------------------------------------------------

_DDL: Final = """
CREATE TABLE IF NOT EXISTS packets(
  thread TEXT NOT NULL, piece TEXT NOT NULL, project TEXT NOT NULL, provider TEXT NOT NULL, half INTEGER NOT NULL,
  moment TEXT NOT NULL, at REAL NOT NULL, before INTEGER, words INTEGER NOT NULL DEFAULT 0, anew INTEGER NOT NULL DEFAULT 0,
  why TEXT NOT NULL DEFAULT '', ended REAL, tokens INTEGER, steps INTEGER, looked REAL NOT NULL DEFAULT 0,
  PRIMARY KEY(thread, at)
) STRICT, WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS packets_at ON packets(at);
CREATE VIEW IF NOT EXISTS packet_pieces AS
  SELECT piece, thread, max(project) AS project, max(half) AS half, min(at) AS began,
         CASE WHEN count(ended) = count(*) THEN max(ended) END AS ended,
         sum(tokens) AS tokens, sum(steps) AS steps, sum(moment = 'findings') AS rounds
    FROM packets GROUP BY thread, piece;
"""
"""`half` is 1 for a piece that gets the packet and 0 for one that only is counted. `before` is the length of the conversation before,
`words` those of the packet, and `anew` whether T3 has begun anew. `why` says why not although the piece was in that half. `tokens`
and `steps` are those from this moment to the next one in the thread, and `ended` is when that was over. `packet_pieces` adds them up
for each piece, and `rounds` is how often it came back with findings."""


def store(state: Path) -> Path:
    return state / "packets" / "packets.sqlite3"


def _rows(state: Path) -> Any:
    return migration_view.opened(store(state))


def _writes(state: Path, wait: float = 1) -> Any:
    return migration_view.writing(state, store(state), wait, also=_DDL)


def anew_at(state: Path, thread: str) -> float:
    """When the conversation of a thread has last begun with a packet, or 0."""
    with _rows(state) as db:
        ask = "SELECT max(at) FROM packets WHERE thread = ? AND half = 1 AND why = ''"
        return (db.execute(ask, (thread,)).fetchone()[0] or 0.0) if db else 0.0


def _note(state: Path, who: Helper, piece: str, half: bool, which: str, now: float, words: int, why: str = "") -> None:  # fmt: skip
    with _writes(state) as db:
        db.execute(
            """INSERT OR REPLACE INTO packets(thread, piece, project, provider, half, moment, at, before, words, why)
               VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                who.thread,
                piece,
                who.project,
                who.provider,
                half,
                which,
                now,
                who.tokens,
                words,
                why,
            ),  # fmt: skip
        )
        db.execute("DELETE FROM packets WHERE at < ?", (now - KEPT_S,))


_RAN: Final = f"""
    SELECT r.run_id, r.thread_id, r.requested_at, r.completed_at, {_json("r", "freshContext")}
      FROM json_each(?) k CROSS JOIN {_RUNS} r INDEXED BY {_RUNS}_thread_ordinal_idx
     WHERE r.thread_id = json_extract(k.value, '$[0]') AND r.requested_at >= json_extract(k.value, '$[1]') ORDER BY r.thread_id, r.ordinal
"""
_USED: Final = f"""
    SELECT u.thread_id, u.started_at, coalesce({_json("u", "turnTokenUsage.inputTokens")}, 0) + coalesce({_json("u", "turnTokenUsage.outputTokens")}, 0)
      FROM json_each(?) k CROSS JOIN {_TURNS} u WHERE u.thread_id = json_extract(k.value, '$[0]') AND u.started_at >= json_extract(k.value, '$[1]')
"""
_STEPS: Final = f"""
    SELECT i.run_id, count(*) FROM json_each(?) k CROSS JOIN {_ITEMS} i INDEXED BY {_ITEMS}_run_ordinal_idx
     WHERE i.run_id = k.value AND i.type IN ('command_execution', 'file_change', 'file_search', 'web_search', 'dynamic_tool', 'subagent')
     GROUP BY i.run_id
"""


def count(state: Path, now: float) -> int:
    """Fill in what has happened since: tokens, steps and the end. Returns how many rows are still open."""
    with _rows(state) as db:
        ask = "SELECT thread, piece, at FROM packets WHERE thread IN (SELECT thread FROM packets WHERE ended IS NULL) ORDER BY thread, at"
        rows: list[tuple[str, str, float]] = db.execute(ask).fetchall() if db else []
    if not rows:
        return 0
    done: list[tuple[Any, ...]] = []
    gone: list[tuple[str, float]] = []
    by: dict[str, list[tuple[str, float]]] = {}
    for thread, piece, at in rows:
        by.setdefault(thread, []).append((piece, at))
    since = json.dumps([(thread, _iso(its[0][1] - 2)) for thread, its in by.items()])
    runs = {thread: list[tuple[Any, ...]]() for thread in by}
    used = {thread: list[tuple[str, int]]() for thread in by}
    with _reader() as t3:
        for run in t3.execute(_RAN, (since,)):
            runs[run[1]].append(run)
        for thread, when, tokens in t3.execute(_USED, (since,)):
            used[thread].append((when or "", tokens))
        steps = dict(t3.execute(_STEPS, (json.dumps([run[0] for its in runs.values() for run in its]),)))  # fmt: skip
    for thread, its in by.items():
        for n, (_, at) in enumerate(its):
            until = its[n + 1][1] if n + 1 < len(its) else None
            begins, ends = _iso(at - 2), _iso(until - 2) if until else "9"
            own = [run for run in runs[thread] if begins <= run[2] < ends]
            if not own:
                # The message was never sent, or was sent once more.
                if now - at > 3600 or until:
                    gone.append((thread, at))
                continue
            last = max((run[3] or "" for run in own), default="")
            rests = all(run[3] for run in own)
            over = until or (rests and now - _seconds(last) > OVER_S)
            done.append((
                sum(tokens for when, tokens in used[thread] if begins <= when < ends),
                sum(steps.get(run[0], 0) for run in own),
                int(bool(own[0][4])), _seconds(last) if over and last else None, now, thread, at,
            ))  # fmt: skip
    with _writes(state) as db:
        db.executemany("UPDATE packets SET tokens = ?, steps = ?, anew = ?, ended = ?, looked = ? WHERE thread = ? AND at = ?", done)  # fmt: skip
        db.executemany("DELETE FROM packets WHERE thread = ? AND at = ?", gone)
    return sum(row[3] is None for row in done)


# ---- The packet ---------------------------------------------------------------------------------------------------------

_SAID: Final = f"""
    SELECT m.updated_at, {_json("m", "text")}, coalesce({_json("m", "senderThreadId")}, {_json("m", "linkedSender.threadId")}) FROM {_MESSAGES} m INDEXED BY {_MESSAGES}_latest_user_idx
     WHERE m.thread_id = ? AND m.role = 'user' AND m.updated_at >= ? AND {_json("m", "notification.source.kind")} IS NULL
       AND {_json("m", "delegatedCompletion")} IS NULL ORDER BY m.updated_at DESC LIMIT 12
"""
# Its own messages stand in the thread of whoever got them.
_WROTE: Final = f"""
    SELECT m.updated_at, {_json("m", "text")} FROM {_MESSAGES} m INDEXED BY {_MESSAGES}_latest_user_idx
     WHERE m.thread_id = ? AND m.role = 'user' AND m.updated_at >= ? AND {_json("m", "senderThreadId")} = ?
     ORDER BY m.updated_at DESC LIMIT 8
"""
_ENDED: Final = f"""
    SELECT m.created_at, {_json("m", "text")} FROM {_MESSAGES} m INDEXED BY {_MESSAGES}_thread_created_idx
     WHERE m.thread_id = ? AND m.role = 'assistant' ORDER BY m.created_at DESC LIMIT 1
"""
_RAN_LAST: Final = f"""
    SELECT r.run_id FROM {_RUNS} r INDEXED BY {_RUNS}_thread_ordinal_idx WHERE r.thread_id = ? ORDER BY r.ordinal DESC LIMIT 4
"""
_COMMANDS: Final = f"""
    SELECT {_json("i", "input", "exitCode", "completedAt")}, substr({_json("i", "output")}, -600)
      FROM {_ITEMS} i INDEXED BY {_ITEMS}_run_ordinal_idx
     WHERE i.run_id = ? AND i.type = 'command_execution' ORDER BY i.ordinal DESC LIMIT 150
"""
_BEFORE: Final = r"(?:\w+=(?:\"[^\"]*\"|\S*)\s+)*(?:(?:timeout(?:\s+-\S+)*\s+\S+|uv run(?:\s+--?\S+)*|npx|pnpm exec|yarn|nice(?:\s+-n\s*\d+)?|\(|time)\s+)*"
_CHECK: Final = re.compile(
    rf"{_BEFORE}(?:(?:python3?\s+-m\s+)?(?:[\w./~-]*/)?(pytest|unittest|vitest|jest|playwright|tsc|eslint|biome|ruff|pyright|pyrefly|mypy|ctest|gradlew?|phpunit|rspec)\b"
    r"|((?:npm|pnpm|bun|cargo|go|make|just|mvn|dotnet)\b.*\b(?:test|check|lint|build|typecheck|verify))\b"
    r"|(?:[\w./~-]*/)?harness (verify-changed|land-check|run|handed run|ui)\b"
    r"|(?:(?:bash|sh|python3?|node)\s+(?:-\S+\s+)*|\.{0,2}~?/)([\w./~-]*(?:check|test|verify|gate|walk)\w*\.(?:sh|py|js|ts|mjs))\b)"
)
"""How a command begins that checks something, and which check it is. One that only speaks of a check begins otherwise."""
_BODY: Final = re.compile(
    r"<<-?\s*(['\"]?)(\w+)\1[^\n]*\n.*?(?:^\s*\2\s*$|\Z)", re.S | re.M
)
_SHELL: Final = re.compile(
    r"\s*(?:$|Shell cwd was reset|Session cwd remains|\[This command modified)"
)
"""What the program of a provider adds to an answer. It says nothing of the check."""
_COMMAND: Final = re.compile(r"""(?:'[^']*'|"(?:\\.|[^"\\])*"|>&\d|[^;|&\n'"])+""")
"""One of the commands in a line. What stands in quotes is not cut."""
_GOES: Final = re.compile(r"(?:^|&&|;)\s*cd\s+(\"[^\"]+\"|'[^']+'|\S+)")
_PLACE: Final = re.compile(
    r"(?<![\w/.-])((?:~?/)?(?:[\w.@+-]+/)*[\w.@+-]+\.[A-Za-z]\w{0,7})(?::(\d+)(?:[-–](\d+))?)?"
)
_STANDING: Final = re.compile(
    r"[^.\n]*\b(?:your task and every earlier instruction|if (?:this|a later message|anything here) seems? to conflict"
    r"|keep the earlier one and tell me)\b[^.\n]*\.?\s*",
    re.I,
)
_T3_OWN: Final = re.compile(
    r"<t3_code_instructions>.*?</t3_code_instructions>\s*", re.S
)
_LINK: Final = re.compile(r"\[([^\]\n]{1,300})\]\((?:t3-thread|file)://[^)\s]+\)")


def _plain(text: str) -> str:
    """What was said, without what stands in every message."""
    return _STANDING.sub("", _LINK.sub(r"\1", _T3_OWN.sub("", text))).strip()


def _cut(text: str, words: int, whole: str = "") -> str:
    """At most so many words, with its lines. It says how much is missing, and where the whole of it is."""
    ends = [one.end() for one in re.finditer(r"\S+", text)]
    if len(ends) <= words:
        return text
    where = f": {whole}" if whole else ""
    return (
        f"{text[: ends[max(words, 1) - 1]]} … [{len(ends) - words} more words{where}]"
    )


def _count(text: str) -> int:
    return len(text.split())


def _seconds(at: str) -> float:
    with suppress(ValueError):
        return datetime.fromisoformat(at).timestamp()
    return 0.0


def _iso(at: float) -> str:
    """As T3 writes it."""
    return datetime.fromtimestamp(at, UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _clock(at: str) -> str:
    from harness_core import words

    return datetime.fromtimestamp(_seconds(at), words.zone()).strftime("%d %b %H:%M")


def _git(folder: Path, *args: str) -> str:
    with suppress(HarnessError, OSError):
        return parity.read(folder, *args, missing=True).decode(errors="replace")
    return ""


class _Work(NamedTuple):
    """Where a helper has really worked, and what it has checked last."""

    folder: Path | None
    checks: list[str]


def _worked(db: sqlite3.Connection, who: Helper) -> _Work:
    """From its own commands: T3 only knows the folder that a thread was begun in."""
    checks, seen, folders = list[str](), set[str](), list[str]()
    for (run,) in db.execute(_RAN_LAST, (who.thread,)).fetchall():
        # harness: allow-loop-io the last turns of one thread, four at most
        for about, output in db.execute(_COMMANDS, (run,)):
            asked, code, at = json.loads(about or "[null,null,null]")
            if not isinstance(asked, str):
                continue
            went = [one.strip("'\"") for one in _GOES.findall(asked)]
            folders += went[-1:]
            its = [one.strip() for one in _COMMAND.findall(_BODY.sub("\n", asked))]
            hits = [(one, hit) for one in its if (hit := _CHECK.match(one)) and "--help" not in one]  # fmt: skip
            line = "; ".join(one for one, _ in hits)
            # Of each check only the last time.
            kinds = {str(next(filter(None, hit.groups()), "")) for _, hit in hits}
            if kinds - seen and len(checks) < 4:
                seen |= kinds
                said = reversed((output or "").splitlines())
                last = next((x.strip() for x in said if not _SHELL.match(x)), "")
                ended = "" if code is None else f" · exit {code}"
                where = f" in `{went[-1]}`" if went else ""
                checks.append(f"- `{line[:400]}`{where}{ended} · {_clock(at or '')} · {threads.one_line(last, 140)}")  # fmt: skip
    edited = [str(Path(one).parent) for one in threads.edited(who.thread)[:3]]
    for one in (*edited, who.folder, *folders):
        at = Path(one).expanduser() if one else None
        if at and at.is_absolute() and (top := _git(at, "rev-parse", "--show-toplevel").strip() if at.is_dir() else ""):  # fmt: skip
            return _Work(Path(top), checks)
    return _Work(None, checks)


def _checkout(folder: Path, line: Row) -> tuple[str, str]:
    """How it stands there, and the commit from which on the work is the helper's own."""
    branch = _git(folder, "branch", "--show-current").strip()
    tip = _git(folder, "rev-parse", "HEAD").strip()
    base = ""
    with suppress(HarnessError, OSError, ValueError):
        from harness_core import own_changes

        since = own_changes.since(folder, branch, tip)
        base = since.commit if since else ""
    said = [f"Folder `{folder}`, branch `{branch or 'none'}`, at {tip[:12]}."]
    # In the first checkout of a repository several work, and then not everything that is new there is the helper's.
    where = _git(folder, "rev-parse", "--absolute-git-dir", "--path-format=absolute", "--git-common-dir").split()  # fmt: skip
    others = len(set(where)) == 1
    if base and base != tip:
        made = _git(
            folder, "log", "--format=%h %s", "-n", "12", f"{base}..{tip}"
        ).strip()
        whose = "Commits, also those of others," if others else "Your commits"
        said += [f"{whose} since {base[:12]}, newest first:\n{made}"] if made else []
    if (handed := str(line.get("tip") or "")) and handed != tip:
        said.append(f"Handed in was {handed[:12]}.")
    open_ = [one for one in _git(folder, "status", "--porcelain").splitlines() if one]
    said.append(f"Not committed{', also of others' if others else ''} ({len(open_)}): " + ", ".join(f"`{one.strip()}`" for one in open_[:15]) if open_ else "Everything is committed.")  # fmt: skip
    return "\n".join(said), base


def _places(folder: Path | None, base: str, text: str, room: int) -> str:
    """The files that the order or the findings name: whether each is there, how large, and what the helper has changed at that place."""
    said, seen, tops = list[str](), set[str](), list[tuple[str, int]]()
    text = text.replace(f"{folder}/", "") if folder else text
    for found in _PLACE.finditer(text):
        name, line = found[1], int(found[2] or 0)
        if name in seen or len(seen) >= 12:
            continue
        at = Path(name).expanduser()
        if not at.is_absolute():
            if not folder:
                continue
            at = folder / name
            if not at.is_file() and "/" not in name:
                hits = _git(folder, "ls-files", "--", f":(glob)**/{name}").splitlines()
                at = folder / hits[0] if len(hits) == 1 else at
        if not at.exists() and "/" not in name:
            # A word with a dot in it, and no file.
            continue
        seen.add(name)
        if not at.exists():
            said.append(f"- `{name}`: not there")
        elif at.is_dir():
            said.append(f"- `{at}`: a folder")
        elif not at.is_file():
            said.append(f"- `{name}`: there, and no ordinary file")
        else:
            with suppress(OSError):
                size = at.stat().st_size
                said.append(f"- `{name}`: {size >> 20} MB" if size > _LARGE else f"- `{name}`: {at.read_bytes().count(b'\n')} lines")  # fmt: skip
            if folder and at.is_relative_to(folder):
                tops.append((str(at.relative_to(folder)), line))
    text = "\n".join(said)
    left = room - _count(text)
    for name, line in tops:
        if not base or left < 60:
            break
        # harness: allow-loop-io the few files that one message names, twelve at most
        change = _near(_git(folder or Path(), "diff", "--no-ext-diff", "--no-textconv", "-U4", base, "--", name), line)  # fmt: skip
        if change:
            part = _cut(f"\nWhat you have changed in `{name}`{f' around line {line}' if line else ''}:\n```diff\n{change}", min(left, 350)) + "\n```"  # fmt: skip
            text, left = text + part, left - _count(part)
    return text


def _near(diff: str, line: int) -> str:
    """The parts of a difference nearest to a line of the file as it is now, or the first ones."""
    parts = re.split(r"(?m)^(?=@@ )", diff)[1:]

    def away(part: str) -> int:
        at = re.match(r"@@ -\S+ \+(\d+)(?:,(\d+))?", part)
        begins, many = (int(at[1]), int(at[2] or 1)) if at else (0, 1)
        return 0 if begins <= line <= begins + many else min(abs(begins - line), abs(begins + many - line))  # fmt: skip

    if line:
        parts = [part for part in sorted(parts, key=away)[:2] if away(part) < 80]
    return "".join(parts).strip()


def _record(folder: Path | None) -> Path | None:
    at = (folder / ".lane/PIECE.md", folder / "PIECE.md") if folder else ()
    return next((one for one in at if one.is_file()), None)


def _person(config: paths.HarnessPaths, folder: Path | None, piece: str, line: Row, most: int) -> str:  # fmt: skip
    """What a person has said about this piece, on whichever machine, the newest first. The helper keeps their own sentence at the top of
    its record."""
    from harness_core import shared_words

    said: list[str] = []
    if at := _record(folder):
        with suppress(OSError):
            top = at.read_text(errors="replace")[:4_000].splitlines()
            quoted = [one.strip("> ").strip() for one in top if one.startswith(">")]
            said += [f"- {_cut(one, 80)}" for one in quoted[:4] if one]
            said += [f"- Your own record of this piece: `{at}`"]
    if asked := str(line.get("asked") or ""):
        said.append(f"- As you quoted it at the hand-in: {_cut(asked, 120)}")
    if ticket_of.KEY.fullmatch(piece):
        with suppress(Exception):
            named = re.compile(rf"\b{re.escape(piece)}\b")
            rows = [row for _, row in shared_words.everywhere(config, visits=False).rows if named.search(row.text)]  # fmt: skip
            for row in sorted(rows, key=lambda one: one.at, reverse=True)[:4]:
                said.append(f"- {_clock(row.at)}: {_cut(_plain(row.text), 90)}")
    text = _cut("\n".join(said), most)
    return (
        text or f"None is known that names {piece}. What the order quotes still counts."
    )


def _said(db: sqlite3.Connection, who: Helper, lead: str, since: str, but: Sequence[str], most: int) -> str:  # fmt: skip
    """What the lead and the helper have written to each other about the piece, the oldest first. The newest gets most room: it holds."""
    theirs = [("the lead" if by == lead else "another agent" if by else "a message", at, raw) for at, raw, by in db.execute(_SAID, (who.thread, since)).fetchall()]  # fmt: skip
    mine = [("you", *row) for row in db.execute(_WROTE, (lead, since, who.thread)).fetchall()] if lead else []  # fmt: skip
    said, left = list[str](), most
    for whose, at, raw in sorted(
        [*theirs, *mine], key=lambda one: one[1], reverse=True
    ):
        text = _plain(str(raw or ""))
        if not text or text in but or left < 40:
            continue
        part = f"- {_clock(at)}, {whose}: {_cut(text, min(left, 260 if len(said) < 2 else 90))}"
        said.append(part)
        left -= _count(part)
    return "\n".join(reversed(said))


_ANEW: Final = "You begin anew here. "
_BELOW: Final = "\n\n---\n\n"
"""Between the order and its packet."""


def first_line(thread: str) -> str:
    return (
        f'{_ANEW}Your earlier conversation is this same thread: t3_thread_read(threadId="{thread}"). '
        "Below the message stands what a program has put together of it. Check it, don't believe it."
    )


NOTE: Final = (
    "If you meet something that others will stumble over as well, such as a trap of a machine or of a tool: "
    '`harness memory add --type reference --name short-name --description "one line"`. '
    "What a helper writes into the memory of its provider in a worktree mostly reaches nobody."
)
"""Eight notes that helpers wrote from 23 to 26 December 2026 lay in the folders of their worktrees. Three of them others had needed."""


def build(config: paths.HarnessPaths, db: sqlite3.Connection, who: Helper, piece: Piece, which: str, line: Row, text: str) -> str:  # fmt: skip
    """The whole message: the line that says what has happened, the order as it was sent, and the packet. The order is never cut."""
    from harness_core import words

    first = first_line(who.thread)
    # An order that fills the packet alone still gets the state of the checkout and the last checks.
    left = max(WORDS - _count(first) - _count(text) - _count(NOTE) - 80, 400)
    work = _worked(db, who)
    began, order = db.execute(_FIRST, (who.thread,)).fetchone() or ("", "")
    order = _plain(order or "")
    lead = str(line.get("lead") or "").partition("\t")[2] or who.parent
    stands, base = _checkout(work.folder, line) if work.folder else ("", "")
    if not stands and who.folder:
        there = (
            "It has no Git."
            if Path(who.folder).is_dir()
            else "It is not there any more."
        )
        stands = f"Folder `{who.folder}`. {there}"
    parts: dict[str, str] = {}

    def add(name: str, said: str, most: int) -> None:
        """The first ones get their room first, wherever they stand in the end."""
        nonlocal left
        if said.strip() and (room := min(left, most)) > 20:
            parts[name] = _cut(said.strip(), room)
            left -= _count(parts[name]) + _count(name) + 1

    person = f"What a person has said about it ({piece.name})"
    places = "The files and lines"
    decided, handed = "What has been decided, and by whom", "How you handed it in"
    before, whole = "The piece before, handed in", f"The first order in this thread ({_clock(began)}). What it says of every piece still stands"  # fmt: skip
    checkout, shown = (
        "The checkout",
        "How it was checked last, word for word, and how it is shown",
    )
    checks = [*work.checks]
    if seen := str(line.get("seen") or ""):
        checks.append(f"- Shown at the hand-in: {_cut(seen, 100)}")
    if which == FOUND:
        again = f"say so once more: `harness desk say \"…\" --unit \"{line['unit']}\" --ready --asked … --seen … --not-done … --different …`" if line else "end with what you have done and what you used to see it"  # fmt: skip
        checks.append(f"- When it is repaired: commit, and {again}. The same reader then gets the difference.")  # fmt: skip
    add(shown, "\n".join(checks), 300)
    add(checkout, stands, 250)
    # At a new piece the record and the hand-in are those of the one before.
    same = which == FOUND
    add(person, _person(config, work.folder if same else None, piece.name, line if same else {}, 260), 260)  # fmt: skip
    add(places, _places(work.folder, base if which == FOUND else "", text, min(800, left // 2)), 800)  # fmt: skip
    if which == FOUND:
        add(decided, _said(db, who, lead, piece.since, (_plain(text), order), min(700, left // 2)), 700)  # fmt: skip
        wrote = db.execute(_ENDED, (who.thread,)).fetchone()
        claims = " ".join(desk.claims("", "", str(line.get("unchecked") or ""), str(line.get("different") or "")))  # fmt: skip
        add(handed, f"{claims}\n{_plain((wrote or ('', ''))[1] or '')}", 220)
        if order != _plain(text):
            add(whole, order, 400)
    else:
        done = (
            f"{line['unit']}: {line['text']}"
            if line
            else threads.one_line(who.title, 90)
        )
        if record := _record(work.folder):
            done += f"\nYour own record of it: `{record}`. Begin a new one."
        add(before, done, 90)
        add(whole, order, 500)
    names = (person, places, decided, handed, before, whole, checkout, shown)
    packet = "\n\n".join(f"## {name}\n{parts[name]}" for name in names if name in parts)
    # What came from commands can hold a password that was typed there.
    return f"{first}\n\n{text}{_BELOW}{words.credential_text_without(packet)}\n\n{NOTE}"


# ---- The two doors ------------------------------------------------------------------------------------------------------


def _leads(who: Helper, line: Row, sender: str) -> bool:
    """Whether this one gives the helper its work: it has begun it, or the helper has handed in to it."""
    return bool(sender) and sender in (
        who.parent,
        str(line.get("lead") or "").partition("\t")[2],
    )


def before_send(
    config: paths.HarnessPaths, call: Row, me: str, now: float
) -> Row | None:
    """What changes in a message that one agent is just sending to another. None leaves it as it is.

    It is only added to: nothing is held back, and nothing is sent twice."""
    text, to = call.get("message"), call.get("threadId")
    if not isinstance(text, str) or not isinstance(to, str) or to == me:
        return None
    if (
        call.get("mode") in ("steer", "restart")
        or "freshContext" in call
        or call.get("outputSchema")
    ):
        return None
    if not (which := moment(text)):
        return None
    with _reader() as db:
        if not (who := _rests(db, to)):
            return None
        old = _at_hand(config.state, who)
        line = _handed(config.state, who, old.since)
        if line is None or not _leads(who, line, me):
            return None
        if which == NEW and (who.tokens is None or who.tokens < LONG):
            return None
        piece = Piece(_named(text), _iso(now)) if which == NEW else old
        half = halves.with_it(PART, piece.name)
        said = build(config, db, who, piece, which, line, text) if half else ""
    if half and _asks(to):
        return None
    _note(config.state, who, piece.name, half, which, now, _count(said))
    return {"message": said, "freshContext": True} if half else None


def _asks(thread: str) -> bool:
    """Whether a question is open there. A message would be its answer. If nobody can say it, one may be."""
    from harness_core import move_there

    try:
        return bool(move_there.asks(thread))
    except move_there.No:
        return True


# A reader that goes on with the next round has a mark in each of its orders, and the last one counts.
_ORDER: Final = f"""
    SELECT {_json("m", "text")} FROM {_MESSAGES} m INDEXED BY {_MESSAGES}_latest_user_idx
     WHERE m.thread_id = ? AND m.role = 'user' AND instr({_json("m", "text")}, '[reading ') > 0
     ORDER BY m.updated_at DESC, m.message_id DESC LIMIT 1
"""


class _Read(NamedTuple):
    """A reader that is just ending with findings, and whose they are."""

    writer: Helper
    piece: Piece
    line: Row
    answer: str


def last_words(payload: Row) -> str:
    """What an agent has said at the end of its turn. Antigravity's hook only says where that stands."""
    if said := payload.get("last_assistant_message") or payload.get("finalModelOutput"):
        return str(said)
    if not (at := payload.get("transcriptPath")) or payload.get("fullyIdle") is False:
        return ""
    with suppress(OSError, ValueError), Path(str(at)).open("rb") as file:
        file.seek(max(0, file.seek(0, 2) - (1 << 19)))
        for line in reversed(file.read().decode(errors="replace").splitlines()):
            if '"PLANNER_RESPONSE"' in line and (
                said := json.loads(line).get("content")
            ):
                return str(said)
    return ""


def _read(state: Path, me: str, last: Callable[[], str]) -> _Read | None:
    with _reader() as db:
        row = db.execute(_OF, (me,)).fetchone()
        parent, how, *_ = json.loads(row[3] or "[null,null]") if row else (None, None)
        if how != "subagent" or not parent:
            return None
        (task,) = db.execute(_ORDER, (me,)).fetchone() or ("",)
        if not (mark := readings.marked(task)):
            return None
        with migration_view.opened(readings.store(state)) as its:
            # One that isn't open any more has been brought already.
            ask = "SELECT thread, tip FROM readings WHERE id = ? AND state = ?"
            asked = its.execute(ask, (mark, readings.OPEN)).fetchone() if its else None
        if not asked or asked[0] != parent:
            return None
        answer = last()
        if readings.verdict(answer, mark, asked[1]).state != readings.FIX:
            return None
        if not (who := _rests(db, parent, me)):
            return None
        piece = _at_hand(state, who)
        line = _handed(state, who, piece.since)
    return None if line is None else _Read(who, piece, line, answer)


def at_end(config: paths.HarnessPaths, provider: str, payload: Row, me: str, now: float, decides: float, holds: Callable[[], bool]) -> bool:  # fmt: skip
    """A reader ends with findings, and T3 is about to bring them to the writer. Bring them first, in a new conversation. True if T3 has
    taken it. T3's own word of the end then finds a writer that is at work already.

    T3 waits for the hook of whoever ends, and `holds` asks for that before `decides` is over. If ours isn't ready in time, nothing is
    sent and all is as it always was."""
    until = time.monotonic() + BRINGS_S.get(provider, HOLDS_S)
    if not (found := _read(config.state, me, lambda: last_words(payload))):
        return False
    who, piece, line = found.writer, found.piece, found.line
    if not halves.with_it(PART, piece.name):
        _note(config.state, who, piece.name, False, FOUND, now, 0)
        return False
    if time.monotonic() > decides or not holds():
        _note(config.state, who, piece.name, True, FOUND, now, 0, LATE)
        return False
    from harness_core import move_t3

    ready, sent = threading.Event(), threading.Event()
    text: list[str] = []

    def send() -> None:
        # The sign-in takes most of the time, so it begins before the packet is ready, and it ends after the reader's hook.
        try:
            with move_t3.begins_anew() as give:
                if (
                    ready.wait(max(0, until - time.monotonic()))
                    and text
                    and time.monotonic() < until
                ):
                    give(who.thread, text[0])
                    sent.set()
        except move_t3.Changed, move_t3.Refused, move_t3.Lost, OSError:
            pass
        finally:
            over.set()

    over = threading.Event()
    threading.Thread(target=send, daemon=True).start()
    try:
        came = (
            f"The reader has read your piece {piece.name} and says FIX. Look at each place first, because it may be repaired already. "
            f"Repair what is still there, see that it works, and hand it in again. The reader's thread is {me}. T3 may bring "
            f"you the same answer once more. It is this one, and needs nothing further.\n\n{found.answer}"
        )
        with _reader() as db:
            said = build(config, db, who, piece, FOUND, line, came)
        if time.monotonic() < until and not _asks(who.thread):
            text.append(said)
    finally:
        ready.set()
    while not (sent.is_set() or over.is_set()) and time.monotonic() < until + 0.4:
        sent.wait(0.02)
    why = "" if sent.is_set() else LATE
    _note(
        config.state,
        who,
        piece.name,
        True,
        FOUND,
        now,
        _count(text[0]) if text else 0,
        why,
    )
    return sent.is_set()


# ---- What `harness` says of it ------------------------------------------------------------------------------------------


def on_board(state: Path, now: float, days: int = 30) -> list[Row]:
    """Each piece, the newest first."""
    with _rows(state) as db:
        if not db:
            return []
        db.row_factory = sqlite3.Row
        ask = "SELECT * FROM packet_pieces WHERE began >= ? ORDER BY began DESC"
        return [dict(row) for row in db.execute(ask, (now - days * 86_400,))]


def missed(state: Path, now: float, days: int = 30) -> dict[str, int]:
    """Of each provider how often it could not begin anew although it was to."""
    with _rows(state) as db:
        ask = "SELECT provider, count(*) FROM packets WHERE half = 1 AND anew = 0 AND looked > 0 AND at >= ? GROUP BY provider"
        return dict(db.execute(ask, (now - days * 86_400,)).fetchall()) if db else {}


def summary(rows: Sequence[Row], missed_: Mapping[str, int]) -> Iterable[str]:
    for half, name in ((1, "with a packet"), (0, "without")):
        its = [row for row in rows if row["half"] == half]
        over = [row for row in its if row["ended"] and row["tokens"]]
        said = f"{name}: {len(its)} pieces, {len(over)} ended"
        if over:
            each = sum(row["tokens"] for row in over) / len(over) / 1e6
            yield f"{said}, {each:.1f} million tokens, {sum(row['steps'] or 0 for row in over) / len(over):.0f} steps and {sum(row['rounds'] for row in over) / len(over):.1f} rounds each"  # fmt: skip
        else:
            yield said
    for provider, many in sorted(missed_.items()):
        yield f"{provider}: could not begin anew {many} times. The message went as it was."
