"""Work begins with a small conversation: whether a helper begins anew in its own thread, with what in its hands, and what it cost.

It happens at two moments and at no other. A lead gives a new piece to a helper whose conversation is long already, or a reader's
findings come back after the hand-in. Then T3 begins a new conversation in the same thread, and with the order the helper gets a
packet. A program puts it together from what is there: T3, the desk, the readings and Git. What it cuts or leaves out it names, with
the way to it.

There are two doors. A message that an agent sends is changed before it goes out (`before_send`), so there is one message, with its
task at T3 as ever. If the reader is the writer's own child, T3 itself brings the answer, so ours goes out at the reader's last hook,
before T3 does it (`at_end`). Whatever goes wrong, the message goes as it was, or T3 brings the answer as always.

If the two sit on two machines, the helper's own one is asked at that moment (`asked`, `found`). It decides, makes the packet and writes
the row, because only there somebody can see how the helper is and what it has changed.

Every piece begins like this. Each time is one row, without a word of what anybody has said. `docs/compact.md` has the rest.
"""

import json
import re
import sqlite3
import threading
import time
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from contextlib import suppress
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from statistics import median
from typing import Any, Final, NamedTuple, cast

from harness_core import (
    desk,
    migration_view,
    neighbours,
    parity,
    paths,
    readings,
    t3_runs,
    threads,
    ticket_of,
)
from harness_core.errors import HarnessError
from harness_core.threads import Address

type Row = dict[str, Any]

SEND: Final = "t3_thread_send"
LONG: Final = 100_000
"""From so many tokens on a conversation is long. A new piece in a shorter one goes on in it."""
LETTERS: Final = 120_000
"""T3 takes no longer message from an agent."""
NEW: Final = "new piece"
FOUND: Final = "findings"
LATE: Final = "too late for T3"
KEPT_S: Final = 90 * 86_400
OVER_S: Final = 86_400
"""If nothing has happened for a piece for so long after its last turn, it counts as ended."""
BRINGS_S: Final = {"codex": 3.4}
"""So long the last hook of a reader is held at most, and `HOLDS_S` for the others. The sign-in at T3 takes 2 seconds, or 5 on a busy
machine, the packet 1 beside it, the message 0.4. In Codex a person has approved 5 for all of it, so there it can be too late."""
HOLDS_S: Final = 11.0
ASKS_S: Final = 8.0
"""So long whoever sends a message waits at most for the helper's machine. Over the line that stays open it takes one to two seconds, and
the first question after a pause three more. A hook before a call has 14."""
SILENT_S: Final = 180
"""A machine from which nothing has come for so long isn't asked. Each one that is awake is heard every minute."""
QUIET_S: Final = 600
"""So long a machine is left alone that hasn't answered, so only one agent waits in vain."""
BESIDE_S: Final = 1.5
LEAVES_S: Final = 0.8
"""So long a packet waits at most for who else is at work, and so long before its own time is over it goes without that."""
BACK_S: Final = 1.0
"""So long before the end of that time the other machine is ready or says no: its answer has to come back as well."""
WROTE_S: Final = 86_400
"""How far back a lead's machine looks for what the helper has written to them. Only there it stands."""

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
    SELECT t.title, p.title, t.created_at, {_json("t", "lineage.parentThreadId", "lineage.relationshipToParent", "worktreePath", "handoff.state", "settledOverride", "delegatedFrom.environmentId", "delegatedFrom.threadId")}
      FROM {_THREADS} t LEFT JOIN {_PROJECTS} p ON p.project_id = t.project_id
     WHERE t.thread_id = ? AND t.archived_at IS NULL AND t.deleted_at IS NULL
"""
# Stricter than `words.TYPED`, which leaves out answers on cards and what a schedule brings: here a mistake would take a person's own
# conversation away. What an agent sends over a link T3 marks as an agent's by itself, from the key of that link. But all that came along
# with a thread that has moved stands there as a person's, also what agents had written, and nobody can say any more whose it was.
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
     WHERE c.thread_id = ?1 AND c.status IN ('pending', 'starting', 'running', 'waiting')
       AND coalesce(c.child_thread_id, {_json("c", "remoteChild.threadId")}, '') <> ?2 LIMIT 1
"""
_FIRST: Final = f"""
    SELECT m.updated_at, {_json("m", "text")} FROM {_MESSAGES} m INDEXED BY {_MESSAGES}_latest_user_idx
     WHERE m.thread_id = ? AND m.role = 'user' ORDER BY m.updated_at, m.message_id LIMIT 1
"""


class Helper(NamedTuple):
    """One thread of this machine that an agent has begun. `tokens` is None if nobody can say how long its conversation is. `child` is one
    of which T3 tells the end to its `parent`, and `there` the machine of that parent, if it is another one."""

    thread: str
    title: str
    project: str
    parent: str
    there: str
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
    parent, how, folder, moved, settled, there, giver = json.loads(more or "[null,null,null,null,null,null,null]")  # fmt: skip
    child = how == "subagent" or bool(there and giver)
    last = db.execute(_LAST, (thread,)).fetchone()
    if moved == "departed" or not last or last[0] != "completed":
        return None
    if settled == "settled" and not child:
        # Somebody has put it away. T3 does that with each child by itself, also with one that was begun from another machine.
        return None
    if db.execute(_OPEN, (thread,)).fetchone() or db.execute(_AT_WORK, (thread, but)).fetchone():  # fmt: skip
        return None
    used, behind = json.loads((db.execute(_TALK, (thread,)).fetchone() or ("[null,null]",))[0] or "[null,null]")  # fmt: skip
    if behind:
        return None
    # The last turn says how long it is now. What stands at the conversation is one turn behind, or from before it was summed up.
    turn = (db.execute(_TURN, (thread,)).fetchone() or (None,))[0]
    used = used if turn is None else turn
    return Helper(
        thread, title or "", project or "", parent or giver or "", "" if parent else there or "", child, folder or "",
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


def order_of(message: str) -> str:
    """What somebody has written, word for word, without the packet that we have put around it."""
    if not message.startswith(_ANEW):
        return message
    first, _, its = message.partition("\n\n")
    if (told := _LONG.search(first)) and its.startswith(_BELOW, int(told[1])):
        return its[: int(told[1])]
    # Somebody has changed it in T3's queue, or a version before has sent it.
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


_SAME_S: Final = 30.0
"""A message and the row of its piece lie so near together. T3 writes it once the row is there."""


class Piece(NamedTuple):
    """The piece at hand, since when, and its order. Empty if it is the first piece: then the order is what the thread began with. None
    if it stands nowhere any more."""

    name: str
    since: str
    order: str | None = ""


def _at_hand(state: Path, db: sqlite3.Connection, who: Helper) -> Piece:
    with _rows(state) as rows:
        ask = "SELECT piece, at FROM packets WHERE thread = ? AND moment = ? ORDER BY at DESC LIMIT 1"
        row = rows.execute(ask, (who.thread, NEW)).fetchone() if rows else None
    known = row[1] - 1 if row else _seconds(who.began) + _SAME_S
    # However much was written since. The newest come first, and the first hit ends it.
    for at, text, _, _ in db.execute(_ALL_SAID, (who.thread, _iso(known))):
        if moment(order := order_of(text or "")) == NEW:
            if row and _seconds(at) <= row[1] + _SAME_S:
                return Piece(row[0], _iso(row[1]), order)
            # One that was given without a packet, because the time was over, only stands in the thread.
            return Piece(_named(_plain(order)), at, order)
    if row:
        return Piece(row[0], _iso(row[1]), None)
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


_DONE: Final = re.compile(
    r"\b(?:hand(?:ed)?[ -]in|ready|done|finished|completed?)\b", re.I
)
_FOUR: Final = re.compile(r"^\W*(?:seen|not done|unchecked)\W{0,4}:", re.I | re.M)
"""The lines with which our helpers hand in."""
_AT_ONCE: Final = 200
"""A hand-in says at once that it is one. Further down "ready" and "done" speak of something else."""
_GOES_ON: Final = re.compile(
    r"\b(?:start(?:ing|s)|moving on|(?:work|go|carry)ing on|go on|continu\w+|phase \w+|(?:step|part|round|piece) \w+ of|so far|half|in progress"
    r"|under ?way|partly|partial\w*|interim|update|status|meanwhile|still|wait(?:s|ing)?|to do|not yet|before I|is running|runs? now)\b"
    r"|\b(?:next|now|then|after that),? (?:I\b|comes?\b|the\b)"
    r"|\bI(?:['’]ll| will| am|['’]m)(?: now| then| next)? (?!done\b|finished\b|free\b|ready\b)\w+"
    r"|\b(?:not|nothing|isn['’]t|aren['’]t) (?:\w+ ){0,2}(?:done|ready|finished|complete)\b",
    re.I,
)
"""Of 134 last words to a lead before a new piece, a week long, 40 are plainly a hand-in. The rest can be one or not, and then the
conversation goes on as it is: a piece that is only half done must never begin anew."""
_TIDIES: Final = 3
"""So many commands somebody still gives after a hand-in, to clean up. With more of them the work goes on."""
_OPEN_YET: Final = re.compile(
    r"\bnot (?:yet )?(?:done|finished|complete)\b|\b(?:need|until I have) your (?:word|answer|decision|go)\b|\bI(?: am|['’]m) stuck\b|\bhalf ?way\b"
    r"|\bstill (?:open|running|missing)\b|\?\W*\Z",
    re.I,
)


def _handed(state: Path, db: sqlite3.Connection, who: Helper, since: str, world: Callable[[], desk.World]) -> Row | None:  # fmt: skip
    """What the helper has said about the piece at hand, if it has handed it in: its line on the desk. A child that has never said anything
    there has handed in with the end of its task, and one with a thread of its own with a message to its lead, which is the `text` then.
    None if it has not, or if it has got work again since."""
    line = _line(state, who.thread)
    if line and line["at"] >= _seconds(since) - 1:
        return line if line["ready"] and not _work_again(db, who, _iso(line["at"])) else None  # fmt: skip
    if who.child and not line:
        return {}
    return {"text": wrote} if (wrote := _wrote_it(state, db, who, world())) else None


def _handed_last(db: sqlite3.Connection, who: Helper, piece: Piece, at: str) -> bool:
    """Whether its hand-in was the last thing that it has done, so that a new conversation with the findings costs it nothing that it has
    learned since. A message that waited keeps the time at which it was sent. So work that began after the hand-in can have an older
    order, and only its turn says when it began. An order that came into a running turn may be for afterwards: then nobody can say which
    of the two was handed in."""
    began, until = _seconds(piece.since) - 1, _seconds(piece.since) + _SAME_S
    last = db.execute(_LAST_TURN, (who.thread, _iso(began), _iso(until))).fetchone()
    if not last or not last[1] or last[1] > at or not (last[2] or piece.order == ""):
        return False
    if db.execute(_CAME, (who.thread, at)).fetchone():
        return False
    edits, commands = db.execute(_DID, (json.dumps([last[0]]), at)).fetchone()
    # The hand-in itself is one of them.
    return not edits and commands <= _TIDIES + 1


def _work_again(db: sqlite3.Connection, who: Helper, since: str, lead: Address | None = None, world: desk.World | None = None) -> bool:  # fmt: skip
    """Whether something has come since that it has to do: a piece or findings, from whomever, also from T3 or from us, who name no
    sender. After a hand-in by message every word of its `lead` counts."""
    for _, text, by, machine in db.execute(_CAME, (who.thread, since)):
        if (text or "").startswith(_ANEW) or moment(text or ""):
            return True
        if world and by and world.now((machine or world.here, by)) == lead:
            return True
    return False


def _lead_of(state: Path, world: desk.World, thread: str) -> Address | None:
    """Who leads this thread of this machine now. The desk notes it within a minute, and before that T3 is asked."""
    from harness_core import who_hears

    me = world.here, thread
    lead = who_hears.leads(world, me)
    if not lead and who_hears.not_known(world, me):
        lead = desk.lead_of(state, world, me)[1]
    return world.now(lead) if lead and lead != desk.NOBODY else None


def _wrote_it(state: Path, db: sqlite3.Connection, who: Helper, world: desk.World) -> str:  # fmt: skip
    """Its last word to its lead, if that is a hand-in: it says at once that the piece is done, not that it goes on, and it was the last
    thing that the helper did. A question to them is none, nor is anything as long as it waits for their answer on the desk."""
    me, lead = (world.here, who.thread), _lead_of(state, world, who.thread)
    if not lead or any(world.now(ask.sender) == me and world.open(ask) for ask in world.asks):  # fmt: skip
        return ""
    text, at, runs = _told(db, who, lead, world)
    if not _hands_in(text) or _work_again(db, who, at, lead, world):
        return ""
    edits, commands = db.execute(_DID, (json.dumps(runs), at)).fetchone()
    return "" if edits or commands > _TIDIES else text


def _told(db: sqlite3.Connection, who: Helper, lead: Address, world: desk.World) -> tuple[str, str, list[str]]:  # fmt: skip
    """What it has said last to its lead, when, and its turns from that one on."""
    from harness_core import waiting

    runs = [run for (run,) in db.execute(_RAN_LAST, (who.thread,)).fetchall()]
    for n, run in enumerate(runs):
        # harness: allow-loop-io the last turns of one thread, four at most
        for name, given, at in db.execute(_CALLED, (run,)):
            tool, its = waiting.asked({"tool_name": name, "tool_input": given})
            to = str(its.get("environmentId") or world.here), str(its.get("threadId"))
            if tool.endswith(SEND) and world.now(to) == lead:
                return _plain(str(its.get("message") or "")), at or "", runs[: n + 1]
    return "", "", []


def _hands_in(text: str) -> bool:
    top = text[:_FEW]
    done = _DONE.search(top[:_AT_ONCE]) or _FOUR.search(text)
    return bool(done) and not _OPEN_YET.search(top) and not _GOES_ON.search(top)


# ---- The rows -----------------------------------------------------------------------------------------------------------

_DDL: Final = """
CREATE TABLE IF NOT EXISTS packets(
  thread TEXT NOT NULL, piece TEXT NOT NULL, project TEXT NOT NULL, provider TEXT NOT NULL, half INTEGER NOT NULL,
  moment TEXT NOT NULL, at REAL NOT NULL, before INTEGER, words INTEGER NOT NULL DEFAULT 0, anew INTEGER NOT NULL DEFAULT 0,
  why TEXT NOT NULL DEFAULT '', ended REAL, tokens INTEGER, steps INTEGER, looked REAL NOT NULL DEFAULT 0,
  PRIMARY KEY(thread, at)
) STRICT, WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS packets_at ON packets(at);
CREATE TABLE IF NOT EXISTS packet_asked(
  at REAL PRIMARY KEY, machine TEXT NOT NULL, took REAL NOT NULL, answered INTEGER NOT NULL, why TEXT NOT NULL
) STRICT, WITHOUT ROWID;
CREATE VIEW IF NOT EXISTS packet_pieces AS
  SELECT piece, thread, max(project) AS project, max(half) AS half, min(at) AS began,
         CASE WHEN count(ended) = count(*) THEN max(ended) END AS ended,
         sum(tokens) AS tokens, sum(steps) AS steps, sum(moment = 'findings') AS rounds
    FROM packets GROUP BY thread, piece;
"""
"""`half` is 0 for a piece from before every one got the packet, that was only counted. Every other one has 1, as the version before writes and
reads it. `before` is the length of the conversation before,
`words` those of the packet, and `anew` whether T3 has begun anew. `tokens` and `steps` are those from this moment to the next one in the thread, and `ended` is when that was over. `packet_pieces` adds them up
for each piece, and `rounds` is how often it came back with findings. `packet_asked` is at the machine that has asked another one: how long
the agent's step has waited, whether an answer came, and why the message went as it was, if it did. Under this
machine's own name stand the findings here that were too late."""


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


def _note(state: Path, who: Helper, piece: str, which: str, now: float, words: int) -> None:  # fmt: skip
    """Only once the message is on its way. What was too late has never been."""
    with _writes(state) as db:
        db.execute(
            """INSERT OR REPLACE INTO packets(thread, piece, project, provider, half, moment, at, before, words)
               VALUES(?, ?, ?, ?, 1, ?, ?, ?, ?)""",
            (
                who.thread,
                piece,
                who.project,
                who.provider,
                which,
                now,
                who.tokens,
                words,
            ),  # fmt: skip
        )
        # A version before also wrote what had been too late, with a reason.
        db.execute("DELETE FROM packets WHERE at < ? OR why != ''", (now - KEPT_S,))


_RAN: Final = f"""
    SELECT r.run_id, r.thread_id, r.requested_at, r.completed_at, {_json("r", "freshContext")}
      FROM json_each(?) k CROSS JOIN {_RUNS} r INDEXED BY {_RUNS}_thread_ordinal_idx
     WHERE r.thread_id = json_extract(k.value, '$[0]') AND r.requested_at >= json_extract(k.value, '$[1]') ORDER BY r.thread_id, r.ordinal
"""
_USED: Final = f"""
    SELECT u.thread_id, u.started_at, {t3_runs.tokens_of("u")}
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

_ALL_SAID: Final = f"""
    SELECT m.updated_at, {_json("m", "text")}, coalesce({_json("m", "senderThreadId")}, {_json("m", "linkedSender.threadId")}), {_json("m", "linkedSender.environmentId")} FROM {_MESSAGES} m INDEXED BY {_MESSAGES}_latest_user_idx
     WHERE m.thread_id = ? AND m.role = 'user' AND m.updated_at >= ? AND {_json("m", "notification.source.kind")} IS NULL
       AND {_json("m", "delegatedCompletion")} IS NULL ORDER BY m.updated_at DESC
"""
_MANY, _SOME = 200, 60
_SAID: Final = f"{_ALL_SAID} LIMIT {_MANY}"
# Its own messages stand in the thread of whoever got them.
_WROTE: Final = f"""
    SELECT m.updated_at, {_json("m", "text")} FROM {_MESSAGES} m INDEXED BY {_MESSAGES}_latest_user_idx
     WHERE m.thread_id = ? AND m.role = 'user' AND m.updated_at >= ? AND coalesce({_json("m", "senderThreadId")}, {_json("m", "linkedSender.threadId")}) = ?
     ORDER BY m.updated_at DESC LIMIT {_SOME}
"""
_CAME: Final = f"""
    SELECT m.updated_at, {_json("m", "text")}, coalesce({_json("m", "senderThreadId")}, {_json("m", "linkedSender.threadId")}), {_json("m", "linkedSender.environmentId")} FROM {_MESSAGES} m INDEXED BY {_MESSAGES}_latest_user_idx
     WHERE m.thread_id = ? AND m.role = 'user' AND m.updated_at > ? ORDER BY m.updated_at DESC LIMIT 12
"""
_DID: Final = f"""
    SELECT coalesce(sum(i.type = 'file_change'), 0), coalesce(sum(i.type = 'command_execution'), 0)
      FROM json_each(?) k CROSS JOIN {_ITEMS} i INDEXED BY {_ITEMS}_run_ordinal_idx
     WHERE i.run_id = k.value AND i.type IN ('file_change', 'command_execution') AND coalesce({_json("i", "completedAt")}, '9') > ?
"""
_ENDED: Final = f"""
    SELECT m.created_at, {_json("m", "text")} FROM {_MESSAGES} m INDEXED BY {_MESSAGES}_thread_created_idx
     WHERE m.thread_id = ? AND m.role = 'assistant' ORDER BY m.created_at DESC LIMIT 1
"""
_RAN_LAST: Final = f"""
    SELECT r.run_id FROM {_RUNS} r INDEXED BY {_RUNS}_thread_ordinal_idx WHERE r.thread_id = ? ORDER BY r.ordinal DESC LIMIT 4
"""
_LAST_TURN: Final = f"""
    SELECT r.run_id, {_json("r", "startedAt")}, EXISTS (SELECT 1 FROM {_RUNS} x INDEXED BY {_RUNS}_thread_ordinal_idx
                                                    WHERE x.thread_id = r.thread_id AND x.requested_at BETWEEN ?2 AND ?3)
      FROM {_RUNS} r INDEXED BY {_RUNS}_thread_ordinal_idx WHERE r.thread_id = ?1 AND {threads.began("r")} ORDER BY r.ordinal DESC LIMIT 1
"""
_WORKED_LAST: Final = f"""
    SELECT r.run_id FROM (SELECT run_id, ordinal FROM {_RUNS} INDEXED BY {_RUNS}_thread_ordinal_idx WHERE thread_id = ? ORDER BY ordinal DESC LIMIT 16) r
     WHERE EXISTS (SELECT 1 FROM {_ITEMS} i INDEXED BY {_ITEMS}_run_ordinal_idx WHERE i.run_id = r.run_id AND i.type = 'command_execution')
     ORDER BY r.ordinal DESC LIMIT 4
"""
"""The last turns in which it did something. After a hand-in come a few short messages, and those say nothing of the checkout."""
_COMMANDS: Final = f"""
    SELECT {_json("i", "input", "exitCode", "completedAt")}, substr({_json("i", "output")}, -600)
      FROM {_ITEMS} i INDEXED BY {_ITEMS}_run_ordinal_idx
     WHERE i.run_id = ? AND i.type = 'command_execution' ORDER BY i.ordinal DESC LIMIT 150
"""
_CALLED: Final = f"""
    SELECT {_json("i", "toolName")}, {_json("i", "input")}, {_json("i", "completedAt")} FROM {_ITEMS} i INDEXED BY {_ITEMS}_run_ordinal_idx
     WHERE i.run_id = ? AND i.type = 'dynamic_tool' AND i.status = 'completed' ORDER BY i.ordinal DESC LIMIT 60
"""
_BEFORE: Final = r"(?:\w+=(?:\"[^\"]*\"|\S*)\s+)*(?:(?:timeout(?:\s+-[ks]\s+\S+|\s+-\S+)*\s+\S+|uv run(?:\s+--?\S+)*|npx|pnpm exec|yarn|nice(?:\s+-n\s*\d+)?|\(|time)\s+)*"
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
    return _spoken(_LINK.sub(r"\1", text))


def _spoken(text: str) -> str:
    """The same with its links: the one to a thread is the only way to whoever sits there."""
    return _STANDING.sub("", _T3_OWN.sub("", text)).strip()


def _cut(text: str, words: int) -> str:
    """At most so many words, with its lines. It says how much is missing. For the last few it isn't worth a look."""
    ends = [one.end() for one in re.finditer(r"\S+", text)]
    if len(ends) <= words + 15:
        return text
    return f"{text[: ends[max(words, 1) - 1]]} … [{len(ends) - words} more words]"


def _count(text: str) -> int:
    return len(text.split())


_HERE: Final = "In this same thread"
_THEIRS: Final = "In your lead's thread"


class _Left:
    """What a packet shows only in part or not at all, and where it is. How the helper reads its own thread stands in the first line."""

    def __init__(self) -> None:
        self.ways: dict[str, dict[str, int]] = {}

    def out(self, what: str, way: str = _HERE, many: int = 0) -> None:
        its = self.ways.setdefault(way, {})
        its[what] = its.get(what, 0) + many

    def cut(self, text: str, most: int, what: str, way: str = _HERE) -> str:
        if (short := _cut(text, most)) != text:
            self.out(what, way, 1)
        return short

    def first[T](self, its: Sequence[T], most: int, what: str, way: str) -> Sequence[T]:  # fmt: skip
        if len(its) > most:
            self.out(what, way, len(its) - most)
        return its[:most]

    def line(self) -> str:
        said = (
            f"{way}: {', '.join(f'{what} ({many:,})' if many else what for what, many in its.items())}."
            for way, its in self.ways.items()
        )
        return f"Not shown here. {' '.join(said)}" if self.ways else ""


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
    more: int
    """So many other kinds of checks have run as well."""


def _worked(db: sqlite3.Connection, who: Helper) -> _Work:
    """From its own commands: T3 only knows the folder that a thread was begun in."""
    checks, seen, folders, more = list[str](), set[str](), list[str](), 0
    for (run,) in db.execute(_WORKED_LAST, (who.thread,)).fetchall():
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
            if kinds - seen and len(checks) == 4:
                seen |= kinds
                more += 1
            elif kinds - seen:
                seen |= kinds
                said = reversed((output or "").splitlines())
                last = next((x.strip() for x in said if not _SHELL.match(x)), "")
                ended = "" if code is None else f" · exit {code}"
                where = f" in `{went[-1]}`" if went else ""
                checks.append(f"- `{line[:400]}{' …' * (len(line) > 400)}`{where}{ended} · {_clock(at or '')} · {threads.one_line(last, 140)}")  # fmt: skip
    edited = [str(Path(one).parent) for one in threads.edited(who.thread)[:3]]
    for one in (*edited, who.folder, *folders):
        # A `cd` that isn't absolute began where the thread did.
        at = Path(who.folder or "/", Path(one).expanduser()) if one else None
        if at and at.is_absolute() and (top := _git(at, "rev-parse", "--show-toplevel").strip() if at.is_dir() else ""):  # fmt: skip
            return _Work(Path(top), checks, more)
    return _Work(None, checks, more)


def _checkout(folder: Path, line: Row, left: _Left) -> tuple[str, str]:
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
        way = f"{base[:12]}..{tip[:12]}"
        made = _git(folder, "log", "--format=%h %s", way).splitlines()
        whose = "Commits, also those of others," if others else "Your commits"
        shown = "\n".join(
            left.first(made, 12, "older commits", f"With `git log {way}`")
        )
        said += [f"{whose} since {base[:12]}, newest first:\n{shown}"] if made else []
    if (handed := str(line.get("tip") or "")) and handed != tip:
        said.append(f"Handed in was {handed[:12]}.")
    open_ = [one for one in _git(folder, "status", "--porcelain").splitlines() if one]
    said.append(f"Not committed{', also of others' if others else ''} ({len(open_)}): " + ", ".join(f"`{one.strip()}`" for one in left.first(open_, 15, "files not committed", "With `git status`")) if open_ else "Everything is committed.")  # fmt: skip
    return "\n".join(said), base


def _places(folder: Path | None, base: str, text: str, order: str, room: int, left: _Left) -> str:  # fmt: skip
    """The files that the findings and the order name: whether each is there, how large, and what the helper has changed at the places that
    `text` names."""
    said, seen, tops, more = list[str](), set[str](), list[tuple[str, int]](), set[str]()  # fmt: skip
    if folder:
        text, order = (one.replace(f"{folder}/", "") for one in (text, order))
    for found in _PLACE.finditer(f"{text}\n{order}"):
        name, line = found[1], int(found[2] or 0)
        if name in seen:
            continue
        if len(seen) >= 12:
            if "/" in name or (folder and (folder / name).is_file()):
                more.add(name)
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
            if folder and at.is_relative_to(folder) and found.start() < len(text):
                tops.append((str(at.relative_to(folder)), line))
    if more:
        left.out("other files that are named", "In the text above", len(more))
    text = "\n".join(said)
    room -= _count(text)
    way = f"With `git diff {base[:12]} -- FILE`"
    for name, line in tops if base else ():
        # harness: allow-loop-io the few files that one message names, twelve at most
        change = _near(_git(folder or Path(), "diff", "--no-ext-diff", "--no-textconv", "-U4", base, "--", name), line)  # fmt: skip
        if change and room < 60:
            left.out("what you have changed in other files", way, 1)
        elif change:
            part = left.cut(f"\nWhat you have changed in `{name}`{f' around line {line}' if line else ''}:\n```diff\n{change}", min(room, 350), "changes cut short", way) + "\n```"  # fmt: skip
            text, room = text + part, room - _count(part)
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


def _even(text: str) -> str:
    return " ".join(text.split()).strip("\"'“”„ .")


def _person(config: paths.HarnessPaths, folder: Path | None, piece: str, line: Row, left: _Left) -> str:  # fmt: skip
    """What a person has said about this piece, on whichever machine, the newest first. The helper keeps their own sentence at the top of
    its record."""
    from harness_core import shared_words

    said: list[str] = []
    whole = set[str]()
    if at := _record(folder):
        with suppress(OSError):
            top = at.read_text(errors="replace")[:4_000].splitlines()
            quoted = [text for one in top if one.startswith(">") and (text := one.strip("> ").strip())]  # fmt: skip
            for one in left.first(quoted, 4, "more quotes", f"In `{at}`"):
                whole.add(_even(one))
                said.append(f"- {left.cut(one, 80, 'quotes cut short', f'In `{at}`')}")
            said.append(f"- Your own record of this piece: `{at}`")

    # "Ship it today" is part of "do not ship it today", so only the same sentence is the same.
    if (asked := str(line.get("asked") or "")) and _even(asked) not in whole:
        whole.add(_even(asked))
        said.append(f"- As you quoted it at the hand-in: {asked}")
    if ticket_of.KEY.fullmatch(piece):
        named = re.compile(rf"\b{re.escape(piece)}\b")
        way = f'With `harness history find --owner "{piece}"`'
        try:
            all_ = shared_words.everywhere(config, visits=False)
            found_ = [row for _, row in all_.rows if piece in row.text and named.search(row.text)]  # fmt: skip
            if behind := [one for one in all_.ages if time.time() - one.at > shared_words.LATE_S]:  # fmt: skip
                left.out("what a person has typed lately on machines that could not be asked", way, len(behind))  # fmt: skip
        except Exception:
            # The helper needs the rest all the same, and can look for itself.
            left.out("what a person has said that names it. It could not be read just now", way)  # fmt: skip
            found_ = []
        found_.sort(key=lambda one: one.at, reverse=True)
        new = [(one.at, text) for one in found_ if _even(text := _plain(one.text)) not in whole]  # fmt: skip
        for when, text in left.first(new, 4, "older words of a person", way):
            if (short := _cut(_about(text, named), 90)) != text:
                left.out("words of a person cut short", way, 1)
            said.append(f"- {_clock(when)}: {short}")
    elif not said:
        left.out("what a person has said about it, because it names no ticket to look for", "With `harness history find --owner WORD`")  # fmt: skip
    return "\n".join(said)


def _about(text: str, named: re.Pattern[str]) -> str:
    """A long message from the paragraph on that names the piece. The ones before it are about something else."""
    at = named.search(text)
    begins = text.rfind("\n", 0, at.start()) + 1 if at else 0
    return f"… {text[begins:]}" if begins and _count(text) > 90 else text


class _Room(NamedTuple):
    """How many words a message gets at most, and all of them together, the newest first."""

    each: int
    all: int


_LEADS, _OTHERS, _LAST_ONES = _Room(400, 1_000), _Room(80, 260), _Room(260, 400)


def _said(db: sqlite3.Connection, who: Helper, lead: str, since: str, but: Collection[str], wrote: Sequence[tuple[str, str]], left: _Left, rooms: Mapping[bool, _Room]) -> str:  # fmt: skip
    """What was written since then, the oldest first. The lead's words hold, so they have a room of their own.
    `wrote` is what the lead's machine has from the helper, if it is another one."""
    theirs = [("your lead" if by == lead else "another agent" if by else "a message", at, raw) for at, raw, by, _ in db.execute(_SAID, (who.thread, since))]  # fmt: skip
    here = db.execute(_WROTE, (lead, since, who.thread)).fetchall() if lead else []
    if len(theirs) == _MANY:
        left.out("messages from before those")
    if _SOME in (len(here), len(wrote)):
        left.out("what you wrote before that", _THEIRS)
    mine = [("you", at, raw) for at, raw in (*here, *wrote) if at >= since]
    said, spent = list[str](), dict[bool, int]()
    for whose, at, raw in sorted([*theirs, *mine], key=lambda one: one[1], reverse=True):  # fmt: skip
        # A message that brought a packet stands there with it.
        text, leads = _spoken(order_of(str(raw or ""))), whose == "your lead"
        if not text or text in but or not (room := rooms.get(leads)):
            continue
        most, way = min(room.each, room.all - spent.get(leads, 0)), _THEIRS if whose == "you" else _HERE  # fmt: skip
        if most < min(30, _count(text)):
            left.out("older messages", way, 1)
            continue
        part = f"- {_clock(at)}, {whose}: {left.cut(text, most, 'messages cut short', way)}"  # fmt: skip
        spent[leads] = spent.get(leads, 0) + _count(part)
        said.append(part)
    return "\n".join(reversed(said))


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


def _beside(state: Path, who: Helper, piece: str, new: bool, until: float) -> Callable[[_Left], str]:  # fmt: skip
    """Who works beside this piece, and who waits for it: at most five lines out of the graph of the work. It's looked up while the rest of the
    packet is made, and the packet doesn't wait for it longer than it can."""
    found: list[list[str]] = []

    def looks() -> None:
        from harness_core import project_views, work_graph

        with suppress(HarnessError, OSError, sqlite3.Error, LookupError, TypeError, ValueError):  # fmt: skip
            if not (repos := desk.works_in(Path(who.folder)) if who.folder else ()):
                found.append([])
                return
            body = project_views.last(state, repos, time.time()) or work_graph.work(work_graph.look(state, repos=repos), inside=True)  # fmt: skip
            ticket = piece if ticket_of.KEY.fullmatch(piece) else ""
            found.append(work_graph.beside(body, (threads.machine(), who.thread), ticket, new=new))  # fmt: skip

    look = threading.Thread(target=looks, daemon=True)
    look.start()

    def said(left: _Left) -> str:
        look.join(max(0.0, min(BESIDE_S, until - LEAVES_S - time.monotonic()) if until else BESIDE_S))  # fmt: skip
        if not found:
            left.out("who else is at work beside it", "With `harness desk graph`")
            return ""
        return "\n".join([*found[0], "All of it: `harness desk graph`."]) if found[0] else ""  # fmt: skip

    return said


def _whose(one: Address) -> str:
    return one[1] if one[0] == threads.machine() else f"{one[1]} on the machine {one[0]}"  # fmt: skip


def first_line(thread: str, lead: Address | None = None, order: str = "") -> str:
    """Where what was before is, and who leads them. T3 says that to nobody at the beginning, and the conversation that knew it is over.
    `order` says of which day and how long their first order in this thread is, if this isn't its piece."""
    leads = f" Your lead is the thread {_whose(lead)}." if lead else ""
    # As a note below the packet it was read by nobody, and a rule for every commit was gone with the second piece.
    rules = f" Before you begin, read your first order there ({order}) with afterPosition=-1, limit=1: what it says of every piece still holds." if order else ""  # fmt: skip
    return f'{_ANEW}What was before is in this same thread: t3_thread_read(threadId="{thread}").{rules}{leads}'


def build(config: paths.HarnessPaths, db: sqlite3.Connection, who: Helper, piece: Piece, which: str, line: Row, text: str, lead: Address | None, wrote: Sequence[tuple[str, str]] = (), before: Piece | None = None, until: float = 0) -> str:  # fmt: skip
    """The whole message: where the helper finds what was before, the message as it was sent, and the packet. The order of the piece is
    whole. Each of the other parts has room of its own, so none can take it from another one, and what is cut is named at the end.
    `before` is the piece that was handed in, when a new one begins. Every other moment is about the piece at hand."""
    from harness_core import words

    left, new = _Left(), which == NEW
    others = _beside(config.state, who, piece.name, new, until)
    work = _worked(db, who)
    began, start = db.execute(_FIRST, (who.thread,)).fetchone() or ("", "")
    start = _T3_OWN.sub("", start or "").strip()
    order = "" if new else (start if piece.order == "" else piece.order or "").strip()
    older = f"{_clock(began)}, {_count(start):,} words" if start and (new or piece.order != "") else ""  # fmt: skip
    if not new and not order:
        left.out("your order for this piece, which could not be found")
    first = first_line(who.thread, lead, older)
    stands, base = _checkout(work.folder, line, left) if work.folder else ("", "")
    if not stands and who.folder:
        there = (
            "It has no Git."
            if Path(who.folder).is_dir()
            else "It is not there any more."
        )
        stands = f"Folder `{who.folder}`. {there}"
    # At a new piece the record and the hand-in are those of the one before.
    parts = {f"What a person has said about it ({piece.name})": _person(config, None if new else work.folder, piece.name, {} if new else line, left)}  # fmt: skip
    old = before or piece
    but = {_spoken(one) for one in (text, order, start, old.order or "")}
    rooms = {True: _LAST_ONES} if new else {True: _LEADS, False: _OTHERS}
    parts["What has been decided, and by whom"] = _said(db, who, lead[1] if lead else "", old.since, but, wrote, left, rooms)  # fmt: skip
    parts["What else is under way beside it"] = others(left)
    whole = f"Your order for this piece ({_clock(piece.since)})"
    if new:
        done = f"{line.get('unit') or threads.one_line(who.title, 90)}: {left.cut(str(line['text']), 90, 'messages cut short')}" if line else threads.one_line(who.title, 90)  # fmt: skip
        if record := _record(work.folder):
            done += f"\nYour own record of it: `{record}`. Begin a new one."
        parts["The piece before, handed in"] = done
    else:
        parts[whole] = order if _spoken(order) != _spoken(text) else ""
        ended = db.execute(_ENDED, (who.thread,)).fetchone() or ("", "")
        claims = str(line["text"]) if line and "unit" not in line else " ".join(desk.claims("", "", str(line.get("unchecked") or ""), str(line.get("different") or "")))  # fmt: skip
        last = left.cut(_plain(ended[1] or ""), 260, "messages cut short")
        parts["How you handed it in"] = f"{claims}\n{last}"
        if which == FOUND:
            unit = f' --unit "{line["unit"]}"' if "unit" in line else ""
            again = f'`harness desk say "…"{unit} --ready --asked … --seen … --not-done … --different …`' if line else "say what you have done and what you used to see it"  # fmt: skip
            parts["How you handed it in"] += (
                f"\nWhen it is repaired: commit, and {again}."
            )
    parts["The files and lines"] = _places(work.folder, "" if new else base, text, order, 800, left)  # fmt: skip
    parts["The checkout"] = stands
    checks = [*work.checks]
    if work.more:
        left.out("other kinds of checks that ran", many=work.more)
    if seen := str(line.get("seen") or ""):
        checks.append(f"- Shown at the hand-in: {seen}")
    parts["How it was checked last, word for word"] = "\n".join(checks)

    def message() -> str:
        packet = [f"## {name}\n{said.strip()}" for name, said in parts.items() if said.strip()]  # fmt: skip
        if packet[0].startswith(f"## {whole}"):
            # The version before doesn't know this heading.
            packet[:2] = reversed(packet[:2])
        # What came from commands can hold a password that was typed there.
        below = words.credential_text_without("\n\n".join([*packet, *filter(None, [left.line()])]))  # fmt: skip
        return f"{first} <!-- the message below has {len(text)} letters -->\n\n{text}{_BELOW}{below}"

    if letters(said := message()) > LETTERS and parts.get(whole):
        left.out("the end of your order for this piece")
        over = letters(message()) - LETTERS
        parts[whole] = parts[whole].strip()[:-over].rpartition(" ")[0]
        said = message()
    return said


def letters(text: str) -> int:
    """As T3 counts them."""
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


# ---- The two doors ------------------------------------------------------------------------------------------------------


def _leads(state: Path, who: Helper, line: Row, sender: Address, world: Callable[[], desk.World]) -> bool:  # fmt: skip
    """Whether this one gives the helper its work: it has begun it, the helper has handed in to it, or it has taken over from them."""
    began = who.there or threads.machine(), who.parent
    lead = neighbours.address(line["lead"]) if line.get("lead") else None
    if sender in (began, lead):
        return True
    return _lead_of(state, world(), who.thread) == world().now(sender)


class _Made(NamedTuple):
    """A message with its packet, or why there is none. `counts` writes the row, once the message is on its way."""

    said: str
    why: str
    counts: Callable[[], None] | None = None


def _anew(config: paths.HarnessPaths, to: str, text: str, sender: Address, now: float, until: float, wrote: Sequence[tuple[str, str]] = ()) -> _Made:  # fmt: skip
    """The message with its packet, if the helper on this machine is to begin anew with it right now, and if that is ready by then."""
    if not (which := moment(text)):
        return _Made("", "nothing new in it")

    def world() -> desk.World:
        return desk.glimpse(config.state, threads.machine())

    with _reader() as db:
        if not (who := _rests(db, to)):
            return _Made("", "at work, or a person has written there")
        old = _at_hand(config.state, db, who)
        line = _handed(config.state, db, who, old.since, world)
        if line is None:
            return _Made("", "not handed in")
        if not _leads(config.state, who, line, sender, world):
            return _Made("", "not from its lead")
        if which == NEW and (who.tokens is None or who.tokens < LONG):
            return _Made("", "short")
        piece = Piece(_named(text), _iso(now)) if which == NEW else old
        said = build(config, db, who, piece, which, line, text, sender, wrote, old, until)  # fmt: skip
    if letters(said) > LETTERS:
        return _Made("", "longer than T3 takes")
    if _asks(to):
        return _Made("", "waits for an answer")
    if time.monotonic() > until:
        return _Made("", LATE)

    def counts() -> None:
        _note(config.state, who, piece.name, which, now, _count(said))

    return _Made(said, "", counts)


def before_send(config: paths.HarnessPaths, call: Row, me: str, now: float, until: float) -> Row | None:  # fmt: skip
    """What changes in a message that one agent is just sending to another. None leaves it as it is, also if it isn't ready `until` then.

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
    here, there = threads.machine(), call.get("environmentId")
    if there and there != here:
        said = _elsewhere(config, str(there), to, text, (here, me), now, until)
    else:
        made = _anew(config, to, text, (here, me), now, until)
        said = made.said
        if made.counts:
            made.counts()
    return {"message": said, "freshContext": True} if said else None


# ---- When the two sit on two machines -----------------------------------------------------------------------------------


def _elsewhere(config: paths.HarnessPaths, there: str, to: str, text: str, me: Address, now: float, until: float) -> str:  # fmt: skip
    """The same from the machine of the helper. It is only asked for a message that one of the two moments could be in, and not if
    somebody else is known to lead there: most findings go from a reader straight to a writer whom they don't lead."""
    from harness_core import who_hears

    if not (which := moment(text)):
        return ""
    world = desk.glimpse(config.state, me[0])
    if (lead := who_hears.leads(world, (there, to))) and lead != world.now(me):
        return ""
    wrote: list[tuple[str, str]] = []
    if which == FOUND:
        # It is only something beside it, so without it the packet is still good.
        with suppress(HarnessError, sqlite3.Error), _reader() as db:
            its = db.execute(_WROTE, (me[1], _iso(now - WROTE_S), to)).fetchall()
            wrote = [(at, _cut(_plain(str(said or "")), 260)) for at, said in its]
    ask = {"do": "anew", "thread": to, "text": text, "sender": [*me], "wrote": wrote}
    most = min(ASKS_S, until - time.monotonic())
    return str(_ask(config, there, ask, most, now).get("message") or "")


def _ask(config: paths.HarnessPaths, there: str, ask: Row, most: float, now: float) -> Row:  # fmt: skip
    """What another machine answers in that time. Nothing in every other case, and then all goes on as it always was."""
    from harness_core import handed, in_time
    from harness_core.neighbours_list import IN_TIME, door_of

    with neighbours.opened(config.state, 0.2) as db:
        its = """SELECT l.name, (SELECT said FROM parts p WHERE p.machine = m.id ORDER BY p.at DESC LIMIT 1)
                   FROM lines l JOIN machines m ON m.id = l.id WHERE l.id = ? AND m.heard > ?"""
        row = db.execute(its, (there, now - SILENT_S)).fetchone() if db else None
    with _rows(config.state) as db, suppress(sqlite3.OperationalError):
        # Before the first question there is no such table.
        vain = db.execute("SELECT 1 FROM packet_asked WHERE machine = ? AND at > ? AND NOT answered", (there, now - QUIET_S)).fetchone() if db else None  # fmt: skip
        row = None if vain else row
    if not row or not row[1] or door_of(row[1]) < IN_TIME or most <= 0:
        # It sleeps, it has just not answered, its harness is older, or this machine has no way to it.
        return {}
    began, how = time.monotonic(), ""
    answer: Row = {}
    try:
        answer = in_time.ask(config, row[0], ask, most)
        how = str(answer.get("why") or "")
    except handed.No as no:
        how = LATE if no.code == "handed_no_answer" else no.code
    except (HarnessError, OSError, ValueError, LookupError) as exc:
        how = type(exc).__name__
    _waited(config.state, there, now, began, bool(answer), how)
    return answer


def _waited(state: Path, there: str, now: float, began: float, answered: bool, how: str) -> None:  # fmt: skip
    with suppress(sqlite3.Error, HarnessError), _writes(state) as db:
        row = now, there, time.monotonic() - began, answered, how
        db.execute("INSERT OR REPLACE INTO packet_asked VALUES(?, ?, ?, ?, ?)", row)
        db.execute("DELETE FROM packet_asked WHERE at < ?", (now - KEPT_S,))


def asked(state: Path, ask: Row, until: float) -> tuple[Row, Callable[[], None] | None]:  # fmt: skip
    """At the helper's machine: what `_elsewhere` wants to know. It counts once the other side has taken it (`in_time`)."""
    sender = desk.address(*map(str, ask["sender"]))
    wrote = [(str(at), str(said)) for at, said in ask["wrote"]]
    config = replace(paths.resolve(), state=state)
    made = _anew(config, str(ask["thread"]), str(ask["text"]), sender, time.time(), until - BACK_S, wrote)  # fmt: skip
    return {"ok": True, "message": made.said, "why": made.why}, made.counts


def found(state: Path, ask: Row, until: float) -> tuple[Row, None]:
    """At the writer's machine: its reader ends on another one, with findings. Whether they are with the writer now."""
    reader = desk.address(*map(str, ask["reader"]))
    config, writer = replace(paths.resolve(), state=state), str(ask["thread"])
    with _reader() as db:
        its = _open_reading(config.state, db, str(ask["mark"]), writer, reader[1], str(ask["answer"]))  # fmt: skip
    why = _gives(config, its, reader, time.time(), until - BACK_S) if its else "not now"
    return {"ok": True, "sent": not why, "why": why}, None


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


class _Order(NamedTuple):
    """Which reading a reader has been given, by whom, and on which machine that one is. Empty if it is this one."""

    mark: str
    writer: str
    there: str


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


def _ordered(me: str) -> _Order | None:
    with _reader() as db:
        row = db.execute(_OF, (me,)).fetchone()
        parent, how, _, _, _, there, giver = json.loads(row[3] or "[null,null,null,null,null,null,null]") if row else (None,) * 7  # fmt: skip
        writer = parent if how == "subagent" else giver if there else None
        if not writer:
            return None
        (task,) = db.execute(_ORDER, (me,)).fetchone() or ("",)
    mark = readings.marked(task)
    away = "" if parent or there == threads.machine() else str(there)
    return _Order(mark, writer, away) if mark else None


def _open_reading(state: Path, db: sqlite3.Connection, mark: str, writer: str, reader: str, answer: str) -> _Read | None:  # fmt: skip
    """The writer on this machine and its piece, if this answer has findings for it and it can begin anew with them."""
    with migration_view.opened(readings.store(state)) as its:
        # One that isn't open any more has been brought already.
        ask = "SELECT thread, unit, tip FROM readings WHERE id = ? AND state = ?"
        given = its.execute(ask, (mark, readings.OPEN)).fetchone() if its else None
    if not given or given[0] != writer:
        return None
    if readings.verdict(answer, mark, given[2]).state != readings.FIX:
        return None
    if not (who := _rests(db, writer, reader)):
        return None
    # Only what was read, and only if they have done nothing since. Otherwise these findings aren't about what they have at hand, and they
    # hear of them in the conversation that they are in.
    line, piece = _line(state, writer), _at_hand(state, db, who)
    if not line or not line["ready"] or (line["unit"], line["tip"]) != given[1:]:
        return None
    if not _handed_last(db, who, piece, _iso(line["at"])):
        return None
    # Their lead may have taken it.
    mark_ = desk.glimpse(state, threads.machine()).mark(desk.key(writer, line["unit"]))
    return None if mark_.over >= line["at"] else _Read(who, piece, line, answer)


def at_end(config: paths.HarnessPaths, provider: str, payload: Row, me: str, now: float, decides: float, holds: Callable[[], bool]) -> bool:  # fmt: skip
    """A reader ends with findings, and T3 is about to bring them to the writer. Bring them first, in a new conversation. True if T3 has
    taken it. T3's own word of the end then finds a writer that is at work already.

    T3 waits for the hook of whoever ends, and `holds` asks for that before `decides` is over. If ours isn't ready in time, nothing is
    sent and all is as it always was. If the writer is on another machine, that one does it, in the same time."""
    until = time.monotonic() + BRINGS_S.get(provider, HOLDS_S)
    if not (order := _ordered(me)):
        return False
    answer = last_words(payload)
    if order.there:
        if not re.search(rf"\bVERDICT {order.mark} FIX\b", answer):
            return False
        if time.monotonic() > decides or not holds():
            return False
        ask = {"do": "found", "thread": order.writer, "mark": order.mark, "answer": answer, "reader": [threads.machine(), me]}  # fmt: skip
        return bool(_ask(config, order.there, ask, until - time.monotonic(), now).get("sent"))  # fmt: skip
    with _reader() as db:
        its = _open_reading(config.state, db, order.mark, order.writer, me, answer)
    if not its:
        return False
    began = time.monotonic()
    if began > decides or not holds():
        why = LATE
    else:
        why = _gives(config, its, (threads.machine(), me), now, until)
    if why == LATE:
        _waited(config.state, threads.machine(), now, began, False, why)
    return not why


def _gives(config: paths.HarnessPaths, its: _Read, reader: Address, now: float, until: float) -> str:  # fmt: skip
    """Send a writer on this machine the findings with its packet, if that is ready by then. Empty if T3 has them, or why it hasn't."""
    who, piece, line = its.writer, its.piece, its.line
    from harness_core import move_t3

    # Either it goes out or the time is over, and whoever has the lock decides which. So nothing goes out afterwards.
    ready, over, one = threading.Event(), threading.Event(), threading.Lock()
    text, sent, lost, late = "", False, False, False

    def send() -> None:
        nonlocal sent, lost
        # The sign-in takes most of the time, so it begins before the packet is ready, and it ends after the reader's hook.
        try:
            with move_t3.begins_anew() as give:
                if ready.wait(max(0, until - time.monotonic())) and text:
                    with one:
                        if not late and time.monotonic() < until:
                            try:
                                give(who.thread, text)
                                sent = True
                            except move_t3.Lost:
                                lost = True
        except move_t3.Changed, move_t3.Refused, move_t3.Lost, OSError:
            pass
        finally:
            over.set()

    threading.Thread(target=send, daemon=True).start()
    try:
        came = (
            f"The reader has read your piece {line.get('unit') or piece.name} and says FIX. Look at each place first, because it may be repaired already. "
            f"Repair what is still there, see that it works, and hand it in again. The reader's thread is {_whose(reader)}. If "
            f"the same answer comes again later, it is this one.\n\n{its.answer}"
        )
        here = threads.machine()
        lead = _lead_of(config.state, desk.glimpse(config.state, here), who.thread)
        if not lead and who.parent:
            lead = who.there or here, who.parent
        with _reader() as db:
            said = build(config, db, who, piece, FOUND, line, came, lead, until=until)
        if letters(said) <= LETTERS and not _asks(who.thread):
            text = said
    finally:
        ready.set()
    over.wait(max(0, until - time.monotonic()))
    with one:
        # What T3 has just been given is waited for here. If it never said whether it has it, its store does.
        gone, late = sent, True
    while lost and not gone:
        # T3 may write it down a moment later.
        again = time.monotonic() < until
        with _reader() as db:
            since = _iso(now - 1)
            # harness: allow-loop-io the same question a few times, for as long as the hook has
            gone = any(order_of(one_ or "") == order_of(text) for _, one_, *_ in db.execute(_CAME, (who.thread, since)))  # fmt: skip
        if not again:
            break
        if not gone:
            time.sleep(0.2)
    if not gone:
        return LATE
    _note(config.state, who, piece.name, FOUND, now, _count(text))
    return ""


# ---- What `harness` says of it ------------------------------------------------------------------------------------------


def own(state: Path, now: float, days: int = 30) -> Row:
    """What this machine tells the others: of each piece whether it had a packet and is over, its tokens, steps and rounds, and the project.
    How each has begun: with a packet or not, how long the conversation before was and how many words the packet had. How often each provider
    could not begin anew, how long other machines were asked in all and at most, and how often with which answer."""
    with _rows(state) as db:
        if not db:
            return {}
        since = (now - days * 86_400,)
        away = (*since, threads.machine())
        # Those without a packet are all from before every piece got one, and stay for as long as their rows, so that there is a before. One
        # that was under way then counts by how it began.
        ask = """SELECT f.half, p.ended IS NOT NULL, coalesce(p.tokens, 0), coalesce(p.steps, 0), p.rounds, p.project, coalesce(f.before, 0), f.words
                   FROM packet_pieces p JOIN packets f ON f.thread = p.thread AND f.at = p.began
                  WHERE p.began >= ? OR NOT f.half ORDER BY p.began DESC"""
        pieces = db.execute(ask, since).fetchall()
        missed = db.execute("SELECT provider, count(*) FROM packets WHERE half = 1 AND why = '' AND anew = 0 AND looked > 0 AND at >= ? GROUP BY provider", since).fetchall()  # fmt: skip
        # A version before had no such table.
        there = db.execute("SELECT 1 FROM sqlite_schema WHERE name = 'packet_asked'").fetchone()  # fmt: skip
        took = db.execute("SELECT coalesce(sum(took), 0), coalesce(max(took), 0) FROM packet_asked WHERE at >= ? AND machine != ?", away).fetchone() if there else (0, 0)  # fmt: skip
        whys: list[tuple[str, int]] = db.execute("SELECT CASE WHEN answered THEN why ELSE 'no answer: ' || why END, count(*) FROM packet_asked WHERE at >= ? AND machine != ? GROUP BY 1", away).fetchall() if there else []  # fmt: skip
        late = db.execute("SELECT count(*) FROM packet_asked WHERE at >= ? AND machine = ?", away).fetchone()[0] if there else 0  # fmt: skip
    return {
        # A version before takes a piece in this form only, and else refuses all that this machine says of its packets.
        "pieces": [[*row[:6]] for row in pieces],
        "begins": [[row[0], *row[6:]] for row in pieces if row[6]],
        "missed": dict(missed),
        "took": [round(1000 * one) for one in took],
        "asked": {why or "begins anew": many for why, many in whys},
        "late": late,
    }


def everywhere(config: paths.HarnessPaths, now: float) -> list[Row]:
    """What all machines have counted, this one as of now and the others as of their last word."""
    from harness_core import neighbours_list

    # Through the same door as what the others say: what they would refuse shows here first.
    here, said = threads.machine(), [neighbours_list.plain(neighbours_list.PACKETS, own(config.state, now))]  # fmt: skip
    with neighbours.opened(config.state) as db:
        rows = neighbours_list.parts(db, neighbours_list.PACKETS) if db else []
    said += [row.said for row in rows if row.machine != here]
    return [one for one in said if "pieces" in one]


def summary(said: Sequence[Row]) -> Iterable[str]:
    pieces = [row for one in said for row in one["pieces"]]
    for packet, name in ((0, "Before, without a packet"), (1, "Since, with a packet")):
        its = [row for row in pieces if row[0] == packet]
        if not its and not packet:
            # Nobody has any left from before.
            continue
        over = [row for row in its if row[1] and row[2]]
        yield f"{name}: {len(its)} pieces in {len({row[5] for row in its})} projects, {len(over)} ended"  # fmt: skip
        # A machine with a version before doesn't say it.
        begins = [
            row for one in said for row in one.get("begins", ()) if row[0] == packet
        ]
        if begins:
            long, words = (median(row[n] for row in begins) for n in (1, 2))
            yield f"  begins with {f'a packet of {words:,.0f} words instead of ' if packet else ''}{long:,.0f} tokens of conversation, in the middle of {len(begins)}"  # fmt: skip
        if over:
            steps, rounds = (sum(row[n] for row in over) / len(over) for n in (3, 4))
            yield f"  finished with {median(row[2] for row in over) / 1e6:.1f} million tokens, in the middle, {steps:.0f} steps and {rounds:.1f} rounds each"  # fmt: skip

    def sums(name: str) -> list[tuple[str, int]]:
        out: dict[str, int] = {}
        for one in said:
            for key, many in cast(dict[str, int], one[name]).items():
                out[key] = out.get(key, 0) + many
        return sorted(out.items(), key=lambda one: (-one[1], one[0]))

    for provider, many in sums("missed"):
        yield f"{provider}: could not begin anew {many} times. The message went as it was."
    if late := sum(one["late"] for one in said):
        yield f"Findings came as ever {late} times, because the new conversation was too late for T3."  # fmt: skip
    if asked_ := sums("asked"):
        times = sum(many for _, many in asked_)
        each, longest = sum(one["took"][0] for one in said) / times, max(one["took"][1] for one in said)  # fmt: skip
        yield (
            f"The helper sat on another machine {times} times, and asking it took {each / 1000:.1f} s, {longest / 1000:.1f} s at most: "
            + ", ".join(f"{why} {many}" for why, many in asked_)
        )
