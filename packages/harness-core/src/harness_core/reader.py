"""Whoever ends a turn in a thread in which a person has written is read once, in the person's place, by a fresh model.

It gets what the person has typed last and the message, and nothing else. If the message waits for something that the agent could do
itself now, the agent gets one line and goes on. That the person's last wish is still open is only noted. What the model says counts only
as far as it has copied it from both sides, and the line quotes the texts themselves and never the model.

It is on for every second thread (`halves`). Each reading is one row, and so is each end in the other half, so that both can be compared.
`docs/reader.md` has the whole of it."""

import sqlite3
import time
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Final, NamedTuple, cast

from harness_core import (
    ask,
    halves,
    handed_turns,
    kept_messages,
    migration_view,
    t3_runs,
    threads,
    words,
)

PART: Final = "reader"
DAY_S: Final = 86_400
WAITS_S: Final = 19.5
"""So long the end of a turn may wait for all of it, in the threads that are read."""
RESTS_S: Final = 15
"""So long after the reading T3 may take until it says that a turn is over. Then nobody writes into the thread any more."""
KEPT_S: Final = 90 * DAY_S
MOST: Final = 10
LETTERS: Final = 9_000
MESSAGE: Final = 4_500
SURE: Final = 60
QUOTED: Final = 220

NOTHING: Final = "nothing to say"
ONLY_NOTED: Final = "something was left open, which is only noted"
"""Of 28 such points on recorded ends the person came back to 5, and to 13 of 26 where an agent waited (27 Dec 2026). So the agent
hears only of the second kind, and the first is asked for and kept, so that the bench can go on comparing."""
WORKED, ANSWERED, NOT_A_WORD = "went on with work", "answered why not", "nothing"  # fmt: skip
KINDS: Final = ("wait", "open")
_WORKS: Final = ("starting", "running", "waiting")

QUESTION: Final = """A coding agent is about to end its turn with a message. You read it first, in the person's place. You have their latest words and the message, nothing else.

Name the one point, if there is one, for which this person would have to send the agent back to work. It is one of two kinds:
wait: the message puts off, waits for or asks about something the agent could do itself now, though the person's words ask for it now or allow it already.
open: the main thing the person's latest words ask for is neither done nor under way nor answered, and the message doesn't say why.

Copy letter by letter the person's words it rests on, and for "wait" also the words of the message.
No point: style, tone, length, a missing detail, a side remark that got no answer; what only the person can do, such as signing in, paying or deciding about other people; something that is running and will report by itself; a question about something that can't be undone; something the person has dropped since.
Most messages are fine. If nothing is plain, say so.

Answer with JSON only: {"points":[{"kind":"wait|open","theirs":"copy, at most 30 words","its":"copy, at most 30 words, or empty","sure":0-100,"do":"what the agent should do now, at most 25 words"}]} with one point or none."""
"""Tried on 83 real ends of turns (`docs/plan.md`). Change it only together with the numbers there."""

_DDL: Final = """
CREATE TABLE IF NOT EXISTS readings(
  id INTEGER PRIMARY KEY, at REAL NOT NULL, thread TEXT NOT NULL, project TEXT NOT NULL, provider TEXT NOT NULL,
  half INTEGER NOT NULL, model TEXT NOT NULL, tokens_in INTEGER NOT NULL, tokens_out INTEGER NOT NULL, seconds REAL NOT NULL,
  why TEXT NOT NULL, kind TEXT NOT NULL, theirs TEXT NOT NULL, wrote REAL NOT NULL, its TEXT NOT NULL, sure INTEGER NOT NULL,
  said REAL NOT NULL, next TEXT NOT NULL DEFAULT '', steps INTEGER NOT NULL DEFAULT 0
) STRICT;
CREATE INDEX IF NOT EXISTS readings_thread ON readings(thread, id);
"""
"""`half` is 1 for a thread that is read. In the other one a row only says that a turn has ended, with an empty `model`. `why` is why the
agent got nothing, and empty if it got its line, at `said`. `wrote` is when the person typed `theirs`. `next` is what the agent did
then, and `steps` with how many calls."""

_THREADS: Final = "orchestration_v2_projection_threads"
_RUNS: Final = "orchestration_v2_projection_runs"
_MESSAGES: Final = "orchestration_v2_projection_messages"
_ITEMS: Final = "orchestration_v2_projection_turn_items"
_REQUESTS: Final = "orchestration_v2_projection_runtime_requests"
_PROJECTS: Final = "projection_projects"
_COLUMNS: Final[dict[str, Mapping[str, str]]] = {
    _THREADS: dict.fromkeys(("thread_id", "project_id"), "TEXT"),
    _PROJECTS: dict.fromkeys(("project_id", "title"), "TEXT"),
    _RUNS: {
        **dict.fromkeys(("run_id", "thread_id", "status", "requested_at"), "TEXT"),
        **{"payload_json": "TEXT", "ordinal": "INTEGER"},
    },
    _MESSAGES: dict.fromkeys(
        ("message_id", "thread_id", "role", "created_at", "updated_at", "payload_json"),
        "TEXT",
    ),
    _ITEMS: {
        **dict.fromkeys(("run_id", "type", "updated_at", "payload_json"), "TEXT"),
        "ordinal": "INTEGER",
    },
    _REQUESTS: dict.fromkeys(("thread_id", "status", "kind", "created_at"), "TEXT"),
}
_INDEXES: Final = {
    _RUNS + "_thread_ordinal_idx": ("thread_id", "ordinal"),
    _RUNS + "_thread_status_idx": ("thread_id", "status"),
    _MESSAGES + "_latest_user_idx": ("thread_id", "updated_at", "message_id"),
    _ITEMS + "_run_ordinal_idx": ("run_id", "ordinal"),
    _REQUESTS + "_thread_status_idx": ("thread_id", "status"),
}
_FUNCTIONS: Final = ("coalesce", "count", "glob", "json_extract", "json_valid", "max", "substr")  # fmt: skip
_OURS: Final = f"{kept_messages.OURS} Before you stop: "


def _json(row: str, name: str) -> str:
    return f"CASE WHEN json_valid({row}.payload_json) THEN json_extract({row}.payload_json, '$.{name}') END"


# A question of an earlier turn stays open for weeks, and its thread has gone on since. So only one of this turn counts.
_STANDS: Final = f"""
    SELECT coalesce(p.title, ''), coalesce(r.run_id, ''), coalesce(r.status, ''),
           EXISTS (SELECT 1 FROM {_RUNS} q INDEXED BY {_RUNS}_thread_status_idx
                    WHERE q.thread_id = t.thread_id AND q.status = 'queued' AND {_json("q", "queueHeld")} IS NOT 1),
           EXISTS (SELECT 1 FROM {_REQUESTS} c INDEXED BY {_REQUESTS}_thread_status_idx
                    WHERE c.thread_id = t.thread_id AND c.status = 'pending' AND c.kind = 'user_input'
                      AND c.created_at >= coalesce({_json("r", "startedAt")}, r.requested_at)),
           coalesce(l.message_id, ''), coalesce(substr({_json("l", "text")}, 1, {len(_OURS)}), ''),
           EXISTS (SELECT 1 FROM {_MESSAGES} m INDEXED BY {_MESSAGES}_latest_user_idx
                    WHERE m.thread_id = t.thread_id AND m.role = 'user' AND m.updated_at >= ?2 AND {words.TYPED})
      FROM {_THREADS} t LEFT JOIN {_PROJECTS} p ON p.project_id = t.project_id
      LEFT JOIN {_RUNS} r INDEXED BY {_RUNS}_thread_ordinal_idx ON r.thread_id = t.thread_id AND r.ordinal = (
           SELECT x.ordinal FROM {_RUNS} x INDEXED BY {_RUNS}_thread_ordinal_idx
            WHERE x.thread_id = t.thread_id AND {threads.began("x")} ORDER BY x.ordinal DESC LIMIT 1)
      LEFT JOIN {_MESSAGES} l ON l.message_id = (
           SELECT n.message_id FROM {_MESSAGES} n INDEXED BY {_MESSAGES}_latest_user_idx
            WHERE n.thread_id = t.thread_id AND n.role = 'user' ORDER BY n.updated_at DESC LIMIT 1)
     WHERE t.thread_id = ?1
"""
_DOES: Final = ", ".join(
    f"'{one}'"
    for one in t3_runs.WORK
    if one not in ("assistant_message", "reasoning", "compaction", "todo_list", "proposed_plan")
)  # fmt: skip
_SINCE: Final = f"""
    SELECT count(*) FROM {_ITEMS} i INDEXED BY {_ITEMS}_run_ordinal_idx
     WHERE i.run_id = ?1 AND i.type IN ({_DOES}) AND coalesce({_json("i", "startedAt")}, i.updated_at) > ?2
"""


_WORDS: Final = f"""
    SELECT {_json("i", "text")} FROM {_ITEMS} i INDEXED BY {_ITEMS}_run_ordinal_idx
     WHERE i.run_id = ? AND i.type = 'assistant_message' ORDER BY i.ordinal DESC LIMIT 1
"""


class Stands(NamedTuple):
    """How a thread stands in T3 at this moment."""

    project: str
    run: str
    status: str
    # Another message begins the next turn by itself.
    queued: bool
    card: bool
    # The last message that came in, from whomever, and how it begins.
    last: str
    begins: str
    typed: bool

    def as_before(self, before: Stands) -> bool:
        """Whether nobody has written since, and no other turn has begun."""
        return (self.run, self.last, self.queued) == (before.run, before.last, False)


class Point(NamedTuple):
    kind: str
    theirs: str
    wrote: float
    its: str
    sure: int


@contextmanager
def _t3() -> Generator[sqlite3.Connection]:
    with t3_runs.table_reader(_COLUMNS, _INDEXES, functions=_FUNCTIONS) as db:
        yield db


def stands(thread: str, now: float) -> Stands | None:
    since = datetime.fromtimestamp(now - DAY_S, UTC).isoformat()[:19]
    with _t3() as db:
        row = db.execute(_STANDS, (thread, since)).fetchone()
    if not row:
        return None
    project, run, status, queued, card, last, begins, typed = row
    return Stands(project, run, status, bool(queued), bool(card), last, begins, bool(typed))  # fmt: skip


# ---- What the model gets, and what counts of its answer -----------------------------------------------------------------


def text(said: Sequence[tuple[float, str]], message: str) -> str:
    """`said` is what the person has typed, the newest first. What doesn't fit any more is the oldest."""
    zone, rows, room = words.zone(), list[str](), LETTERS
    for at, typed in said[:MOST]:
        one = typed if len(typed) <= 3_500 else f"{typed[:2_500]} […] {typed[-900:]}"
        if len(one) > room:
            break
        room -= len(one)
        rows.append(f"[{datetime.fromtimestamp(at, zone or UTC):%d %b %H:%M}] {one}")
    asked = "\n\n".join(reversed(rows))
    return f"THE PERSON'S LATEST WORDS, oldest first\n\n{asked}\n\nTHE MESSAGE\n\n{message[-MESSAGE:]}"


def _bare(said: str) -> tuple[str, list[int]]:
    """Without spaces and signs, and where each letter of that stands in the text."""
    kept = [(low, at) for at, one in enumerate(said) for low in one.lower() if low.isalnum()]  # fmt: skip
    return "".join(low for low, _ in kept), [at for _, at in kept]


def quoted(copy: object, said: str) -> str:
    """These words as they stand in the text, or nothing if they don't. A model shortens a long copy in its middle or at its end, so
    the first 60 letters have to be there, and only what is really there is given back."""
    wanted, (bare, at) = _bare(str(copy or ""))[0], _bare(said)
    if len(wanted) < 8 or (begin := bare.find(wanted)) < 0 and (begin := bare.find(wanted[:60])) < 0:  # fmt: skip
        return ""
    size = 0
    while size < len(wanted) and begin + size < len(bare) and wanted[size] == bare[begin + size]:  # fmt: skip
        size += 1
    return said[at[begin] : at[begin + size - 1] + 1]


def checked(answer: Mapping[str, Any], said: Sequence[tuple[float, str]], message: str) -> tuple[Point | None, str]:  # fmt: skip
    """The point, or why there is none."""
    points: object = answer.get("points")
    rows = cast(list[object], points) if isinstance(points, list) else None
    if rows is None or not all(isinstance(one, dict) for one in rows):
        return None, ask.BROKEN
    if not rows:
        return None, NOTHING
    one = cast(dict[str, Any], rows[0])
    kind, sure = one.get("kind"), one.get("sure")
    if kind not in KINDS or not isinstance(sure, int | float):
        return None, ask.BROKEN
    theirs, wrote = next(((found, at) for at, typed in said if (found := quoted(one.get("theirs"), typed))), ("", 0.0))  # fmt: skip
    its = quoted(one.get("its"), message)
    if not theirs or not its and (kind == "wait" or _bare(str(one.get("its") or ""))[0]):  # fmt: skip
        return None, "its copy doesn't stand in the texts"
    if sure < SURE:
        return None, f"less than {SURE} % sure"
    return Point(str(kind), theirs, wrote, its, int(sure)), ""


def asks(said: Sequence[tuple[float, str]], message: str, limit_s: float) -> tuple[ask.Reply, Point | None, str]:  # fmt: skip
    """The model's answer, the point in it, and why there is none."""
    reply = ask.ask(QUESTION, text(said, message), limit_s=limit_s)
    point, why = checked(reply.answer, said, message) if reply.answer is not None else (None, reply.why)  # fmt: skip
    return reply, point, why


def on_bench(moment: Mapping[str, Any]) -> dict[str, Any]:
    """What the agent would hear at a recorded moment: `harness bench try harness_core.reader:on_bench --at end`. Its `words` are the
    oldest first."""
    said = [(float(at), str(typed)) for at, typed in reversed(moment["words"])][:MOST]
    reply, point, _ = asks(said, str(moment["shown"][-1][1]), ask.LIMIT_S)
    found = list[dict[str, Any]]()
    if point and point.kind == "wait" and reply.answer:
        # What is to be done isn't said to the agent. Without it the judge doesn't know what the point is about.
        do = str(reply.answer["points"][0].get("do") or "")
        found.append({"kind": point.kind, "theirs": point.theirs, "its": point.its, "do": do, "sure": point.sure})  # fmt: skip
    return {"points": found, "tokens": reply.tokens_in + reply.tokens_out, "seconds": reply.seconds,
            "error": "" if reply.answer is not None else reply.why}  # fmt: skip


def _same(one: str, other: str) -> bool:
    """Whether both quote the same words of the person. A model cuts them out a little differently each time."""
    a, b = _bare(one)[0], _bare(other)[0]
    size = SequenceMatcher(None, a, b, autojunk=False).find_longest_match().size
    return size >= 0.6 * min(len(a), len(b))


ONE_ANSWER: Final = (
    "They read only your last message, so say there again what counts from this one."
)
"""T3 folds away what an agent has said before it goes on in the same turn. Tried on 27 Dec 2026: a whole report was gone."""


def line(point: Point) -> str:
    def says(copy: str) -> str:
        return f'"{threads.one_line(copy, QUOTED).replace(chr(34), chr(39))}"'

    when = datetime.fromtimestamp(point.wrote, words.zone() or UTC)
    wrote = f"Before you stop: they wrote {says(point.theirs)} ({when:%-d %b, %H:%M})."
    rest = "If not, say in one sentence why. This is a check by the harness and no new permission."
    return f"{wrote} Your message says {says(point.its)}. If that is yours to do now, do it. {rest}"


# ---- The end of a turn --------------------------------------------------------------------------------------------------


def at_end(provider: str, said: Mapping[str, Any], state: Path, me: str, decided: float, holds: Callable[[], bool], ready: Callable[[], None]) -> str:  # fmt: skip
    """The line for an agent that is about to end its turn. Empty if there is none, or if it has gone into the thread as a message.

    `ready` is called as soon as it is clear that nobody has to wait, and `holds` before the model is asked. If that says no, or the
    time `decided` has passed, whoever asks has gone on already."""
    began, now = time.monotonic(), time.time()
    waits, with_it = provider == "claude", halves.with_it(PART, me)
    again = bool(said.get("stop_hook_active"))
    if not with_it or again:
        ready()
    now_ = stands(me, now)
    if now_ is None or not now_.typed and not again:
        ready()
        return ""
    message = _message(said) or (_from_t3(me, now_) if with_it and not waits else "")
    if again or now_.begins == _OURS:
        # This turn has gone on, or was begun, for an earlier line. It is never read a second time.
        ready()
        if with_it:
            _settle(state, me, now_, message)
        return ""
    why = _why_not(said, now_, message) if with_it else "not read"
    if not waits:
        ready()
    if not why and (waits and time.monotonic() > decided or not holds()):
        why = "T3 was too slow, or too many are read at once"
    if why:
        ready()
        _note(state, now, me, provider, now_, None, None, why)
        return ""
    typed = words.typed_last(me, MOST)
    left = WAITS_S - (time.monotonic() - began) if waits else ask.LIMIT_S
    reply, point, why = asks(typed, message, left)
    if point and point.kind != "wait":
        why = ONLY_NOTED
    elif point and any(_same(point.theirs, one) for one in raised(state, me)):
        why = "the same words were raised before"
    if point and not why:
        why = _too_late(me, now_, waits)
    if point and not why and not waits:
        why = _sends(me, line(point))
    _note(state, now, me, provider, now_, reply, point, why)
    return f"{line(point)} {ONE_ANSWER}" if point and not why and waits else ""


def _message(said: Mapping[str, Any]) -> str:
    message = said.get("last_assistant_message") or said.get("finalModelOutput")
    return words.credential_text_without(message[-2 * MESSAGE :]) if isinstance(message, str) else ""  # fmt: skip


def _from_t3(me: str, its: Stands) -> str:
    """Antigravity calls its hook without the last message, so T3 is asked for it as soon as it has written down the end."""
    until = time.monotonic() + RESTS_S
    while (now_ := stands(me, time.time())) and now_.run == its.run and now_.status in _WORKS:  # fmt: skip
        if time.monotonic() > until:
            return ""
        time.sleep(0.5)
    with _t3() as db:
        row = db.execute(_WORDS, (its.run,)).fetchone()
    return _message({"last_assistant_message": row[0]}) if row else ""


def _why_not(said: Mapping[str, Any], its: Stands, message: str) -> str:
    """Why the end of this turn isn't read."""
    how = handed_turns._end("Stop", said)[0]  # pyright: ignore[reportPrivateUsage]
    return next(
        (
            why
            for is_, why in (
                (how != handed_turns.ENDED, "the turn didn't end by itself"),
                (its.card, "it ended with a question on a card"),
                (its.queued, "the next message begins a turn by itself"),
                (not message.strip(), "it ended without a message"),
            )
            if is_
        ),
        "",
    )


def _too_late(me: str, before: Stands, waits: bool) -> str:
    """Whether something has happened while it was read. Then the person has the word, or the agent is at work already."""
    until = time.monotonic() + RESTS_S
    while True:
        now_ = stands(me, time.time())
        if now_ is None or not now_.as_before(before):
            return "somebody has written meanwhile"
        if waits:
            return "" if now_.status in _WORKS else "the turn was stopped meanwhile"
        if now_.status == "completed":
            return ""
        if now_.status not in _WORKS:
            return "the turn didn't end by itself"
        if time.monotonic() > until:
            return "the thread went on by itself"
        time.sleep(0.5)


def _sends(me: str, said: str) -> str:
    """Into a thread that rests, and not as the answer to a question that is still open there. Why not, if it didn't go."""
    from harness_core import move_t3, move_there

    try:
        if move_there.asks(me):
            return "a question to the person is open there"
        move_t3.t3("thread", "send", me, "-", text=f"{kept_messages.OURS} {said}", seconds=30)  # fmt: skip
    except move_there.No, move_t3.Busy, move_t3.Changed:
        return "T3 didn't take the message"
    return ""


# ---- What is kept -------------------------------------------------------------------------------------------------------


def store(state: Path) -> Path:
    return state / "reader" / "readings.sqlite3"


def _note(state: Path, at: float, me: str, provider: str, its: Stands, reply: ask.Reply | None, point: Point | None, why: str) -> None:  # fmt: skip
    one, now = point or Point("", "", 0.0, "", 0), time.time()
    cost = (ask.MODEL, reply.tokens_in, reply.tokens_out, reply.seconds) if reply else ("", 0, 0, 0.0)  # fmt: skip
    said = now if point and not why else 0.0
    row = (at, me, its.project, provider, int(halves.with_it(PART, me)), *cost, why, *one, said)  # fmt: skip
    with migration_view.writing(state, store(state), also=_DDL) as db:
        db.execute(
            "INSERT INTO readings(at, thread, project, provider, half, model, tokens_in, tokens_out, seconds, why, kind, theirs, wrote, its, sure, said)"
            f" VALUES({', '.join('?' * len(row))})",
            row,
        )
        db.execute("DELETE FROM readings WHERE at < ?", (now - KEPT_S,))


def raised(state: Path, me: str) -> list[str]:
    """The words of the person that this thread was already reminded of."""
    with migration_view.opened(store(state)) as db:
        ask_ = "SELECT theirs FROM readings WHERE thread = ? AND said > 0"
        return [theirs for (theirs,) in db.execute(ask_, (me,))] if db else []


def _settle(state: Path, me: str, its: Stands, message: str) -> None:
    """What the agent has done after its line. It has ended the turn again."""
    with migration_view.opened(store(state)) as db:
        ask_ = "SELECT id, said FROM readings WHERE thread = ? AND said > 0 AND next = '' ORDER BY id DESC LIMIT 1"
        row = db.execute(ask_, (me,)).fetchone() if db else None
    if not row:
        return
    since = datetime.fromtimestamp(row[1], UTC).isoformat(timespec="milliseconds")[:23]
    with _t3() as t3:
        steps = int(t3.execute(_SINCE, (its.run, since)).fetchone()[0])
    next_ = WORKED if steps else ANSWERED if message.strip() else NOT_A_WORD
    with migration_view.writing(state, store(state), also=_DDL) as db:
        db.execute("UPDATE readings SET next = ?, steps = ? WHERE id = ?", (next_, steps, row[0]))  # fmt: skip


def rows(state: Path, since: float = 0) -> list[dict[str, Any]]:
    """All that is kept, the oldest first."""
    with migration_view.opened(store(state)) as db:
        if db is None:
            return []
        found = db.execute("SELECT * FROM readings WHERE at >= ? ORDER BY id", (since,))
        names = [str(one[0]) for one in found.description]
        return [dict(zip(names, row, strict=True)) for row in found]
