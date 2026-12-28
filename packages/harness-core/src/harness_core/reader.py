"""Whoever ends a turn in a thread in which a person has written is read once, in the person's place, by a fresh model.

It gets what the person has said last, each word with its number: typed, answered on a card or refused. And the message. If the message
waits for something that the agent could do itself now, the agent gets one line and goes on. That the person's last wish is still open is
only noted. What the model says counts only as far as it has copied it from exactly the word that it names, and a second look finds nothing
against it. The line quotes whole sentences of the texts themselves and never the model. In doubt nobody is told anything.

It is on in every thread. Each end is one row, also one that isn't read, with the reason. `docs/reader.md` has the whole of it."""

import json
import re
import sqlite3
import time
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, NamedTuple, cast

from harness_core import (
    ask,
    handed,
    handed_turns,
    history_text,
    kept_messages,
    migration_view,
    t3_runs,
    threads,
    words,
)

DAY_S: Final = 86_400
WAITS_S: Final = 19.3
"""So long after `decided` the end of a turn may wait for all of it, in the threads that are read. The listener lets go of it after 20
seconds, and `decided` is 0.2 after its beginning."""
RESTS_S: Final = 15
"""So long after the reading T3 may take until it says that a turn is over. Then nobody writes into the thread any more."""
KEPT_S: Final = 90 * DAY_S
IN_ALL: Final = "2026-12-27"
"""The day on which it came on in every thread. It is the same for all machines, as the objections before and since are those of all of them."""
MOST: Final = 10
LETTERS: Final = 9_000
MESSAGE: Final = 4_500
SURE: Final = 45
"""How sure the model says it is tells little (`docs/plan-background.md`), and a second look comes after it. So only a mere guess is dropped."""
QUOTED: Final = 220
WHOLE: Final = 400
"""A sentence of the person is quoted whole or not at all: what turns it round can stand at its other end. Of 1,018 real ones 98 % are
not longer than that (27 Dec 2026)."""
PASTED: Final = 40
"""Among so many last messages of the agent it is looked for whether the person has only pasted a sentence back."""

NOTHING: Final = "nothing to say"
REMINDED: Final = "they have said nothing new since the last line"
ONLY_NOTED: Final = "something was left open, which is only noted"
"""Of 28 such points on recorded ends the person came back to 5, and to 13 of 26 where an agent waited (27 Dec 2026). So the agent
hears only of the second kind, and the first is asked for and kept, so that the bench can go on comparing."""
WORKED, ANSWERED, NOT_A_WORD = "went on with work", "answered why not", "nothing"  # fmt: skip
KINDS: Final = ("wait", "open")
NOT_THERE: Final = "its copy doesn't stand in the word that it names, or in the message"
_SPEAKS: Final = {
    "back": "a second look: they have taken it back, or meant something else",
    "busy": "a second look: it is under way, or something else comes first",
    "theirs": "a second look: only they can do or decide it",
}
_WORKS: Final = ("starting", "running", "waiting")

QUESTION: Final = """A coding agent is about to end its turn with a message. You read it first, in the person's place. You have what the person said last, numbered, the oldest first: typed, answered on a card, or refused. Then the message. Often they paste some of the agent's own text and answer behind it. Then only the answer is theirs.

First work out what they want at the end. A later word can take an earlier one back, hold it up, narrow it, replace it or answer it, and then the earlier one no longer counts.

Name the one point, if there is one, for which this person would have to send the agent back to work. It is one of two kinds:
wait: the message puts off, waits for or asks about something the agent could do itself now, though what the person wants at the end asks for it now or allows it already.
open: the main thing the person's latest words ask for is neither done nor under way nor answered, and the message doesn't say why.

Give the number of the word it rests on and copy a whole sentence from it, letter by letter. For "wait" copy also the words of the message.
No point: style, tone, length, a missing detail, a side remark that got no answer; what only the person can do, such as signing in, paying or deciding about other people; something that runs, waits in a line or lies with a helper, a reviewer or another agent; a question about something that can't be undone; a word that is about something else than what the message waits for; a word that says no to it, not yet, or only if. The word has to ask for it or allow it.
No point either, whatever they wrote earlier: the message asks whether a picture, a mockup, a page, a draft or a text is right as it is shown, or which of several to take. Only the person can look at it, and a wish for the thing is no yes to what they were shown.
Most messages are fine. If nothing is plain, say so.

Answer with JSON only: {"points":[{"kind":"wait|open","from":number,"theirs":"copy, one whole sentence","says":"yes if this sentence asks for it or allows it, no if it says no, not yet or only if","since":"what a later number says that takes it back, holds it up, limits or answers it, copied. Empty if there is none, or if it only asks for the same again","its":"copy, at most 30 words, or empty","sure":0-100,"do":"what the agent should do now, at most 25 words"}]} with one point or none."""
AGAINST: Final = """A check wants to send a coding agent back to work, because its message waits for something that the person has asked for or allowed. You decide whether it may. If the point is wrong, the agent does what the person doesn't want, and that is far worse than silence.

You have what the person said last, numbered, the oldest first: typed, answered on a card, or refused. Then the agent's message, and then the point. Look for what speaks against it:
back: the word, read whole, or a later one says no to it, not yet or only if, takes it back, holds it up, limits or replaces it. Or it was about something else than what the message waits for.
busy: what the message waits for runs already, waits in a line, lies with a helper, a reviewer, another agent or a service, or can't begin before something else is over.
theirs: only the person can do or decide it, or it can't be undone. Whether something that is shown to them is right, or which of several to take, is always theirs: a wish for the thing is no yes to a picture of it.
none: nothing speaks against it. The person would say: why do you ask, just do it.

Answer with JSON only: {"against":"back|busy|theirs|none","why":"at most 20 words"}"""
"""Both tried on real ends of turns (`docs/plan-background.md`). Change them only together with the numbers there."""

_DDL: Final = """
CREATE TABLE IF NOT EXISTS readings(
  id INTEGER PRIMARY KEY, at REAL NOT NULL, thread TEXT NOT NULL, project TEXT NOT NULL, provider TEXT NOT NULL,
  half INTEGER NOT NULL, model TEXT NOT NULL, tokens_in INTEGER NOT NULL, tokens_out INTEGER NOT NULL, seconds REAL NOT NULL,
  why TEXT NOT NULL, kind TEXT NOT NULL, theirs TEXT NOT NULL, wrote REAL NOT NULL, its TEXT NOT NULL, sure INTEGER NOT NULL,
  said REAL NOT NULL, next TEXT NOT NULL DEFAULT '', steps INTEGER NOT NULL DEFAULT 0
) STRICT;
CREATE INDEX IF NOT EXISTS readings_thread ON readings(thread, id);
"""
"""`half` is 0 for an end from before the reader was on in every thread, in a thread that wasn't read. Every other one has 1, as the version
before writes and reads it. `model` is empty if none was asked. `why` is why the agent got nothing, and empty if it got its line, at `said`. `wrote` is when the person typed `theirs`. `next` is what the agent did
then, and `steps` with how many calls."""

_THREADS: Final = "orchestration_v2_projection_threads"
_RUNS: Final = "orchestration_v2_projection_runs"
_MESSAGES: Final = "orchestration_v2_projection_messages"
_ITEMS: Final = "orchestration_v2_projection_turn_items"
_REQUESTS: Final = "orchestration_v2_projection_runtime_requests"
_TALKS: Final = "orchestration_v2_projection_provider_threads"
_CHILDREN: Final = "orchestration_v2_projection_subagents"
_PROJECTS: Final = "projection_projects"
_COLUMNS: Final[dict[str, Mapping[str, str]]] = {
    _THREADS: dict.fromkeys(("thread_id", "project_id", "payload_json"), "TEXT"),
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
        **dict.fromkeys(
            ("run_id", "node_id", "type", "updated_at", "payload_json"), "TEXT"
        ),
        "ordinal": "INTEGER",
    },
    _REQUESTS: dict.fromkeys(
        ("thread_id", "node_id", "status", "created_at", "resolved_at", "payload_json"),
        "TEXT",
    ),
    _TALKS: dict.fromkeys(("thread_id", "updated_at", "payload_json"), "TEXT"),
    _CHILDREN: dict.fromkeys(("thread_id", "status", "payload_json"), "TEXT"),
}
_INDEXES: Final = {
    _RUNS + "_thread_ordinal_idx": ("thread_id", "ordinal"),
    _RUNS + "_thread_status_idx": ("thread_id", "status"),
    _MESSAGES + "_latest_user_idx": ("thread_id", "updated_at", "message_id"),
    _MESSAGES + "_thread_created_idx": ("thread_id", "created_at", "message_id"),
    _ITEMS + "_run_ordinal_idx": ("run_id", "ordinal"),
    _ITEMS + "_node_ordinal_idx": ("node_id", "ordinal"),
    _REQUESTS + "_thread_status_idx": ("thread_id", "status"),
    _TALKS + "_thread_idx": ("thread_id",),
    # A lead can have had thousands of helpers, and each row holds all that the helper has answered.
    _CHILDREN + "_settled_idx": (
        "thread_id",
        "status",
        "completion_delivery_state",
        "run_id",
    ),
}
_FUNCTIONS: Final = ("coalesce", "count", "glob", "json_array_length", "json_extract", "json_group_array", "json_valid", "max", "substr")  # fmt: skip
_OURS: Final = f"{kept_messages.OURS} Before you stop: "


def _json(row: str, *names: str) -> str:
    wanted = ", ".join(f"'$.{name}'" for name in names)
    return f"CASE WHEN json_valid({row}.payload_json) THEN json_extract({row}.payload_json, {wanted}) END"


def _spoken(row: str) -> str:
    """What a person has clicked says something only as an answer or as a no. That a command may run is no word about anything else, and
    ten of those would hide the answer before them."""
    return f"({_json(row, 'decision')} IN ('decline', 'cancel') OR {_json(row, 'answers')} IS NOT NULL)"


_STANDS: Final = f"""
    SELECT coalesce(p.title, ''), coalesce(r.run_id, ''), coalesce(r.status, ''),
           EXISTS (SELECT 1 FROM {_RUNS} q INDEXED BY {_RUNS}_thread_status_idx
                    WHERE q.thread_id = t.thread_id AND q.status = 'queued' AND {_json("q", "queueHeld")} IS NOT 1),
           coalesce((SELECT max(c.created_at) FROM {_REQUESTS} c INDEXED BY {_REQUESTS}_thread_status_idx
                      WHERE c.thread_id = t.thread_id AND c.status = 'pending'), ''),
           coalesce({_json("r", "startedAt")}, r.requested_at, ''),
           coalesce(l.message_id, ''), coalesce(substr({_json("l", "text")}, 1, {len(_OURS)}), ''),
           coalesce((SELECT m.updated_at FROM {_MESSAGES} m INDEXED BY {_MESSAGES}_latest_user_idx
                      WHERE m.thread_id = t.thread_id AND m.role = 'user' AND m.updated_at >= ?2 AND {words.TYPED}
                      ORDER BY m.updated_at DESC LIMIT 1), ''),
           coalesce((SELECT max(a.resolved_at) FROM {_REQUESTS} a INDEXED BY {_REQUESTS}_thread_status_idx
                      WHERE a.thread_id = t.thread_id AND a.status = 'resolved' AND a.resolved_at >= ?2 AND {_spoken("a")}), ''),
           coalesce((SELECT json_array_length({_json("b", "pendingBackgroundTasks")}) FROM {_TALKS} b INDEXED BY {_TALKS}_thread_idx
                      WHERE b.thread_id = t.thread_id ORDER BY b.updated_at DESC LIMIT 1), 0),
           (SELECT json_group_array(coalesce({_json("h", "title")}, '')) FROM {_CHILDREN} h INDEXED BY {_CHILDREN}_settled_idx
             WHERE h.thread_id = t.thread_id AND h.status IN ('pending', 'starting', 'running', 'waiting')),
           coalesce({_json("t", "lineage.relationshipToParent")}, '') = 'subagent'
      FROM {_THREADS} t LEFT JOIN {_PROJECTS} p ON p.project_id = t.project_id
      LEFT JOIN {_RUNS} r INDEXED BY {_RUNS}_thread_ordinal_idx ON r.thread_id = t.thread_id AND r.ordinal = (
           SELECT x.ordinal FROM {_RUNS} x INDEXED BY {_RUNS}_thread_ordinal_idx
            WHERE x.thread_id = t.thread_id AND {threads.began("x")} ORDER BY x.ordinal DESC LIMIT 1)
      LEFT JOIN {_MESSAGES} l ON l.message_id = (
           SELECT n.message_id FROM {_MESSAGES} n INDEXED BY {_MESSAGES}_latest_user_idx
            WHERE n.thread_id = t.thread_id AND n.role = 'user' ORDER BY n.updated_at DESC LIMIT 1)
     WHERE t.thread_id = ?1
"""
# An answer on a card is a message of its own only on one of T3's ways, and a refusal nearly never is one. Here all of them stand. Whatever
# is older than all that counts of what they have typed isn't opened.
_CLICKED: Final = f"""
    SELECT r.resolved_at, {_json("r", "answers", "decision", "feedback")}, {_json("i", "questions", "prompt", "reason")}
      FROM {_REQUESTS} r INDEXED BY {_REQUESTS}_thread_status_idx
      LEFT JOIN {_ITEMS} i INDEXED BY {_ITEMS}_node_ordinal_idx ON i.node_id = r.node_id AND i.type IN ('user_input_request', 'approval_request')
     WHERE r.thread_id = ? AND r.status = 'resolved' AND r.resolved_at >= ? AND {_spoken("r")} ORDER BY r.resolved_at DESC LIMIT ?
"""
_BEFORE: Final = f"""
    SELECT {_json("m", "text")} FROM {_MESSAGES} m INDEXED BY {_MESSAGES}_thread_created_idx
     WHERE m.thread_id = ? AND m.created_at < ? AND m.role = 'assistant' ORDER BY m.created_at DESC LIMIT {PASTED}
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
    """How a thread stands in T3 at this moment. All times are as T3 writes them, and empty if there is none."""

    project: str
    run: str
    status: str
    # Another message begins the next turn by itself.
    queued: bool
    # When the last question or request was put to the person that is still open, of whatever kind.
    card: str
    began: str
    # The last message that came in, from whomever, and how it begins.
    last: str
    begins: str
    # When the person has typed last, and answered on a card or refused, in the last 24 hours.
    typed: str
    clicked: str
    # How many commands of its own go on in the background, and what its helpers are called that are at work.
    behind: int
    helpers: tuple[str, ...]
    # A helper of another thread. There T3 marks an agent's answer on a card as the person's.
    child: bool

    @property
    def spoke(self) -> str:
        return self.typed if self.child else max(self.typed, self.clicked)

    @property
    def asks(self) -> bool:
        """Whether it waits for the person. A question from before they wrote last stays open for weeks, and they have passed it by."""
        return bool(self.card) and self.card >= min(self.began, self.spoke)

    def as_before(self, before: Stands) -> bool:
        """Whether nobody has written or clicked since, and no other turn has begun."""
        return (self.run, self.last, self.spoke, self.queued) == (before.run, before.last, before.spoke, False)  # fmt: skip


TYPED, CLICKED, REFUSED = "typed", "answered on a card", "refused"
BY_WHOM: Final = "answered on a card, perhaps by another agent"


class Said(NamedTuple):
    """One word of the person: typed, chosen on a card, or a no to what an agent wanted to do. In a helper's thread also what somebody has
    chosen there."""

    at: float
    text: str
    how: str = TYPED
    asked: str = ""
    """The question on the card, or what they have refused."""


class Point(NamedTuple):
    kind: str
    theirs: str
    wrote: float
    its: str
    sure: int
    word: Said = Said(0.0, "")


@contextmanager
def _t3() -> Generator[sqlite3.Connection]:
    with t3_runs.table_reader(_COLUMNS, _INDEXES, functions=_FUNCTIONS) as db:
        yield db


def stands(thread: str, now: float) -> Stands | None:
    with _t3() as db:
        row = db.execute(_STANDS, (thread, _second(now - DAY_S))).fetchone()
    if not row:
        return None
    project, run, status, queued, card, began, last, begins, typed, clicked, behind, helpers, child = row  # fmt: skip
    return Stands(project, run, status, bool(queued), card, began, last, begins, typed, clicked, behind, tuple(json.loads(helpers)), bool(child))  # fmt: skip


def said_last(thread: str, child: bool) -> list[Said]:
    """What the person has said last in this thread, the newest first, without passwords."""
    said = [Said(at, text) for at, text in words.typed_last(thread, MOST)]
    # With so many typed words none that was clicked before them is among the last.
    since = _second(said[-1].at) if len(said) == MOST else ""
    with _t3() as db:
        rows = db.execute(_CLICKED, (thread, since, MOST)).fetchall()
    return sorted([*said, *_clicks(rows, child)], key=lambda one: -one.at)[:MOST]


def _clicks(rows: Sequence[tuple[str, str | None, str | None]], child: bool) -> list[Said]:  # fmt: skip
    """In a helper's thread what was chosen is mostly an agent's word, so there it only counts against something."""
    said, clean = list[Said](), words.credential_text_without
    for at, gave, asked in rows:
        answers, decision, feedback = json.loads(gave or "[null, null, null]")
        questions, prompt, reason = json.loads(asked or "[null, null, null]")
        named = {str(q.get("id")): history_text.words_of(q.get("question")) for q in history_text.items_of(questions)}  # fmt: skip
        if decision in ("decline", "cancel"):
            what = history_text.words_of(prompt) or history_text.words_of(reason) or "; ".join(named.values())  # fmt: skip
            said.append(Said(_time(at), clean(history_text.words_of(feedback)), REFUSED, clean(what)))  # fmt: skip
        for key, one in history_text.table_of(answers).items():
            how = BY_WHOM if child else CLICKED
            said.append(Said(_time(at), clean(history_text.words_of(one)), how, clean(named.get(key, key))))  # fmt: skip
    return said


# ---- What the model gets, and what counts of its answer -----------------------------------------------------------------


def shown(said: Sequence[Said]) -> list[Said]:
    """As many as there is room for. `said` has the newest first, and what doesn't fit any more is the oldest."""
    out, room = list[Said](), LETTERS
    for one in said[:MOST]:
        room -= len(_cut(one.text))
        if room < 0:
            break
        out.append(one)
    return out


def _cut(text: str) -> str:
    return text if len(text) <= 3_500 else f"{text[:2_500]} […] {text[-900:]}"


def text(
    said: Sequence[Said], message: str, at: float, helpers: Sequence[str] = ()
) -> str:
    """The oldest is number 1, and `said` has the newest first."""
    zone, rows = words.zone() or UTC, list[str]()
    now = f"{datetime.fromtimestamp(at, zone):%d %b %H:%M}"
    for number, one in enumerate(reversed(said), 1):
        how = "" if one.how == TYPED else f", {one.how}"
        about = f': "{threads.one_line(one.asked, 300)}"' if one.asked else ""
        rows.append(f"[#{number}, {datetime.fromtimestamp(one.at, zone):%d %b %H:%M}{how}{about}] {_cut(one.text)}")  # fmt: skip
    asked = "\n\n".join(rows)
    busy = "\n".join(f"- {threads.one_line(one, 120) or 'a helper'}" for one in helpers[:12])  # fmt: skip
    at_work = (
        f"\n\nHELPERS THAT ARE AT WORK FOR THE AGENT NOW\n\n{busy}" if busy else ""
    )
    return f"WHAT THE PERSON SAID LAST, oldest first\n\n{asked}{at_work}\n\nTHE MESSAGE, written {now}\n\n{message[-MESSAGE:]}"


def _bare(said: str) -> tuple[str, list[int]]:
    """Without spaces and signs, and where each letter of that stands in the text."""
    kept = [(low, at) for at, one in enumerate(said) for low in one.lower() if low.isalnum()]  # fmt: skip
    return "".join(low for low, _ in kept), [at for _, at in kept]


_ENDS: Final = re.compile(r"(?<=[.!?…])[\"'”’)\]*_]*\s+|\n[ \t]*\n\s*")
"""Where a sentence ends: at its sign, or at an empty line. Not at the end of a line, because many write on without a sign."""
_GOES_ON: Final = re.compile(
    r"(?:\.\.|…|(?<![^\W_])(?:[\d.]*\d|(?:[^\W\d_]\.)*[^\W\d_]|vs|etc|incl|approx|resp|ca|no|nr|bzw|usw|evtl)\.)$",
    re.I,
)
"""And where it doesn't in spite of the sign: "1.", "a.", "e.g.", "don't ... do it". If one of these is an end after all, the quotation is
only longer."""
_POINT: Final = re.compile(r"[ \t>]*(?:[-*•–+]|[(\[*_]*(?:\d+|[^\W\d_])[.)][)\]*_]*)\s")
_MAY_BEGIN: Final = re.compile(r"\n|:[ \t]")
"""A point of a list begins with a sentence, a line or behind a colon."""


def _found(copy: object, said: str) -> list[tuple[int, int]]:
    """Where these words stand in the text. A model shortens a long copy in its middle or at its end, so the first 60 letters have to be
    there, and only what is really there counts."""
    wanted, (bare, at) = _bare(str(copy or ""))[0], _bare(said)
    if len(wanted) < 8 and wanted != bare or not wanted:
        # "yes" is one if it is all that was said, and else it stands in every second text.
        return []
    looks = wanted if wanted in bare else wanted[:60]
    found, begin = list[tuple[int, int]](), bare.find(looks)
    while begin >= 0:
        size = len(looks)
        while size < len(wanted) and begin + size < len(bare) and wanted[size] == bare[begin + size]:  # fmt: skip
            size += 1
        found.append((at[begin], at[begin + size - 1] + 1))
        begin = bare.find(looks, begin + size)
    return found


def quoted(copy: object, said: str) -> str:
    """These words with the rest of their sentence, as it stands in the text. Nothing if they aren't there, or if they stand there in
    several sentences: then nobody knows which one is meant.

    What turns a sentence round is a part of it: "don't", "only when", "not before". So nobody ever hears the words without it, and with
    a point of a list comes what stands above the list."""
    cuts = [(one.start(), one.end()) for one in _ENDS.finditer(said) if one[0].count("\n") > 1 or not _GOES_ON.search(said, max(0, one.start() - 20), one.start())]  # fmt: skip
    whole = set[str]()
    for begin, end in _found(copy, said):
        stop = next((before for before, _ in cuts if before >= end), len(said))
        whole.add(said[_begins(said, begin, cuts) : stop].strip())
    return whole.pop() if len(whole) == 1 else ""


def _begins(said: str, at: int, cuts: Sequence[tuple[int, int]]) -> int:
    """Where that begins which belongs to the sentence at this place. A list has all that stands above it, up to the next empty line."""
    starts = [0, *(after for _, after in cuts)]
    parts = [0, *(after for before, after in cuts if said.count("\n", before, after) > 1)]  # fmt: skip
    lines = (one.end() for one in _MAY_BEGIN.finditer(said))
    points = [one for one in (*starts, *lines) if _POINT.match(said, one)]
    start = max(one for one in starts if one <= at)
    # Longer than that it isn't quoted anyway.
    while start and at - start <= WHOLE:
        part = max(one for one in parts if one <= start)
        listed = [one for one in points if part <= one <= start]
        if listed and min(listed) > part:
            start = part
        elif listed or start == part and said[start - 1] in " \t":
            start = max((one for one in parts if one < part), default=0)
        elif said[:start].rstrip()[-1:] in (":", ","):
            start = max(one for one in starts if one < start)
        else:
            break
    return start


def checked(answer: Mapping[str, Any], said: Sequence[Said], message: str) -> tuple[Point | None, str]:  # fmt: skip
    """The point, or why there is none. `said` is what the model has seen, the newest first."""
    points: object = answer.get("points")
    rows = cast(list[object], points) if isinstance(points, list) else None
    if rows is None or not all(isinstance(one, dict) for one in rows):
        return None, ask.BROKEN
    if not rows:
        return None, NOTHING
    one = cast(dict[str, Any], rows[0])
    kind, sure, number = one.get("kind"), one.get("sure"), one.get("from")
    if kind not in KINDS or not isinstance(sure, int | float) or type(number) is not int:  # fmt: skip
        return None, ask.BROKEN
    if not 1 <= number <= len(said):
        return None, NOT_THERE
    word = said[len(said) - number]
    theirs, its = quoted(one.get("theirs"), word.text), _its(one.get("its"), message)
    if not theirs or not its and (kind == "wait" or _bare(str(one.get("its") or ""))[0]):  # fmt: skip
        return None, NOT_THERE
    if word.how == BY_WHOM:
        return None, "it rests on what an agent may have chosen"
    if word.how == REFUSED or str(one.get("says") or "").lower()[:3] != "yes":
        return None, "it rests on a no"
    if len(theirs) > WHOLE:
        return None, "the sentence is too long to quote it whole"
    if _bare(str(one.get("since") or ""))[0]:
        return None, "they have said something else about it later"
    if sure < SURE:
        return None, f"less than {SURE} % sure"
    return Point(str(kind), theirs, word.at, its, int(sure), word), ""


def _its(copy: object, message: str) -> str:
    whole = quoted(copy, message)
    return whole if 0 < len(whole) <= QUOTED else next((message[a:b] for a, b in _found(copy, message)), "")  # fmt: skip


def asks(said: Sequence[Said], message: str, at: float, limit_s: float, helpers: Sequence[str] = ()) -> tuple[ask.Reply, Point | None, str]:  # fmt: skip
    """The model's answer, the point in it, and why there is none. A point that the agent would hear is looked at a second time, by one
    that only looks for what speaks against it. `seconds` and tokens are those of both."""
    began, said = time.monotonic(), shown(said)
    reads = text(said, message, at, helpers)
    reply = ask.ask(QUESTION, reads, limit_s=limit_s)
    point, why = checked(reply.answer, said, message) if reply.answer is not None else (None, reply.why)  # fmt: skip
    if not point or point.kind != "wait" or reply.answer is None:
        return reply, point, why
    left = limit_s - (time.monotonic() - began)
    if left < 1:
        return reply, point, ask.LATE
    do = threads.one_line(str(reply.answer["points"][0].get("do") or ""), QUOTED)
    number = len(said) - said.index(point.word)
    about = f'THE POINT\n\nIt rests on #{number}: "{point.theirs}"\nThe message says: "{point.its}"\nThe agent would then do this now: {do}'  # fmt: skip
    second = ask.ask(AGAINST, f"{reads}\n\n{about}", limit_s=left)
    reply = reply._replace(
        tokens_in=reply.tokens_in + second.tokens_in,
        tokens_out=reply.tokens_out + second.tokens_out,
        seconds=round(reply.seconds + second.seconds, 1),
    )
    if second.answer is None:
        return reply._replace(answer=None, why=second.why), point, second.why
    against = second.answer.get("against")
    return reply, point, "" if against == "none" else _SPEAKS.get(str(against), ask.BROKEN)  # fmt: skip


def on_bench(moment: Mapping[str, Any]) -> dict[str, Any]:
    """What the agent would hear at a recorded moment: `harness bench try harness_core.reader:on_bench --at end`. Its `words` are the
    oldest first."""
    said = [Said(float(at), str(typed)) for at, typed in reversed(moment["words"])]
    at, message = moment["shown"][-1]
    reply, point, why = asks(said, str(message), float(at), ask.LIMIT_S)
    found = list[dict[str, Any]]()
    if point and point.kind == "wait" and not why and reply.answer:
        # What is to be done isn't said to the agent. Without it the judge doesn't know what the point is about.
        do = str(reply.answer["points"][0].get("do") or "")
        found.append({"kind": point.kind, "theirs": point.theirs, "its": point.its, "do": do, "sure": point.sure})  # fmt: skip
    return {"points": found, "tokens": reply.tokens_in + reply.tokens_out, "seconds": reply.seconds,
            "error": "" if reply.answer is not None else reply.why}  # fmt: skip


def pasted(thread: str, point: Point) -> bool:
    """Whether the sentence is the agent's own, which the person has pasted back to answer behind it."""
    wanted, before = _bare(point.theirs)[0], datetime.fromtimestamp(point.wrote, UTC).isoformat()[:23]  # fmt: skip
    with _t3() as db:
        rows = db.execute(_BEFORE, (thread, before)).fetchall()
    return len(wanted) >= 20 and any(wanted in _bare(str(one or ""))[0] for (one,) in rows)  # fmt: skip


ONE_ANSWER: Final = (
    "They read only your last message, so say there again what counts from this one."
)
"""T3 folds away what an agent has said before it goes on in the same turn. Tried on 27 Dec 2026: a whole report was gone."""


def line(point: Point) -> str:
    def says(copy: str, most: int = QUOTED) -> str:
        plain = copy.replace("**", "").replace('"', "'")
        return f'"{threads.one_line(plain, most)}"'

    when = datetime.fromtimestamp(point.wrote, words.zone() or UTC)
    theirs = says(point.theirs, WHOLE + 1)
    how = f"answered {theirs} to {says(point.word.asked)}" if point.word.how == CLICKED else f"wrote {theirs}"  # fmt: skip
    wrote = f"Before you stop: they {how} ({when:%-d %b, %H:%M})."
    rest = "If not, say in one sentence why. This is a check by the harness and no new permission."
    return f"{wrote} Your message says {says(point.its)}. If that is yours to do now, do it. {rest}"


# ---- The end of a turn --------------------------------------------------------------------------------------------------


def at_end(provider: str, said: Mapping[str, Any], state: Path, me: str, decided: float, holds: Callable[[], bool], ready: Callable[[], None]) -> str:  # fmt: skip
    """The line for an agent that is about to end its turn. Empty if there is none, or if it has gone into the thread as a message.

    `ready` is called as soon as it is clear that nobody has to wait, and `holds` before the model is asked. If that says no, or the
    time `decided` has passed, whoever asks has gone on already."""
    now = time.time()
    waits = provider == "claude"
    again = bool(said.get("stop_hook_active") or said.get("continuationActive"))
    if again or not waits:
        ready()
    now_ = stands(me, now)
    if now_ is None or not now_.spoke and not again:
        ready()
        return ""
    last = _last(state, me)
    # This turn has gone on, or was begun, for an earlier line. Or they have said nothing since that line, whoever else has written: all
    # that they had said was weighed then, and a second line could only be about the same.
    ours, rests = again or now_.begins == _OURS, bool(last and last.at >= _time(now_.spoke))  # fmt: skip
    if ours or rests:
        ready()
    why = REMINDED if rests else _why_not(said, now_, _handed_out(state, me, now))
    message = _message(said)
    if not message and not waits and not (now_.asks if ours else why):
        message = _from_t3(me, now_)
    # Only the turn that has got the line says what followed it. If that one was broken off, nobody knows.
    if last and not last.next and (_time(now_.began) <= last.at if waits else now_.begins == _OURS):  # fmt: skip
        _settle(state, last, now_, message)
    if ours:
        return ""
    why = why or ("" if message.strip() else "it ended without a message")
    if not why and (waits and time.monotonic() > decided or not holds()):
        why = "T3 was too slow, or too many are read at once"
    if why:
        ready()
        _note(state, now, me, provider, now_, None, None, why)
        return ""
    left = decided + WAITS_S - time.monotonic() if waits else ask.LIMIT_S
    if not (said_ := said_last(me, now_.child)):
        ready()
        _note(state, now, me, provider, now_, None, None, "they have typed no words")
        return ""
    reply, point, why = asks(said_, message, now, left, now_.helpers)
    if point and point.kind != "wait":
        why = ONLY_NOTED
    elif point and not why and last and point.wrote <= last.at:
        why = REMINDED
    elif point and not why and point.word.how == TYPED and pasted(me, point):
        why = "it is the agent's own sentence, which they have pasted back"
    if point and not why:
        why = _too_late(me, now_, waits)
    if point and not why and waits and time.monotonic() > decided + WAITS_S:
        why = ask.LATE
    # Written down before it is sent. If anything ends this in between, it is never said rather than said twice.
    row, why = _note(state, now, me, provider, now_, reply, point, why)
    if point and not why and not waits and (why := _sends(me, line(point))):
        _unsaid(state, row, why)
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


def _handed_out(state: Path, me: str, now: float) -> bool:
    """Whether a command that this thread has handed out still runs, here or on another machine. Its end begins a turn by itself."""
    ask_ = "SELECT 1 FROM handed_out WHERE thread = ? AND over = 0 AND begun + longest > ? AND id NOT IN (SELECT id FROM handed_read)"
    with handed.reading(state) as db:
        return bool(db and db.execute(ask_, (me, now)).fetchone())


_CUT: Final = re.compile(r"MAX_|HALTED|INJECTED|TERMINAL_", re.I)
"""How Antigravity names an end at one of its own limits, at a step that ends everything, or by somebody else's hand (its own
`docs/hooks.md`). A name that isn't known here keeps nobody from being read."""


def _why_not(said: Mapping[str, Any], its: Stands, handed_out: bool) -> str:
    """Why the end of this turn isn't read. All of it is known at once, so nobody waits for it."""
    how, behind, _ = handed_turns._end("Stop", said)  # pyright: ignore[reportPrivateUsage]
    cut = _CUT.search(str(said.get("terminationReason") or ""))
    return next(
        (
            why
            for is_, why in (
                (how != handed_turns.ENDED or cut, "the turn didn't end by itself"),
                (its.asks, "a question to the person is open"),
                (its.queued, "the next message begins a turn by itself"),
                (behind or its.behind or handed_out, "something of it runs in the background"),
            )
            if is_
        ),
        "",
    )  # fmt: skip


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


class Last(NamedTuple):
    """The last line that a thread has got."""

    id: int
    at: float
    next: str


def _time(at: str) -> float:
    return datetime.fromisoformat(at).timestamp() if at else 0.0


def _second(at: float) -> str:
    """As T3 writes it, up to the second, so nothing of that second is before it."""
    return datetime.fromtimestamp(at, UTC).isoformat()[:19]


def _note(state: Path, at: float, me: str, provider: str, its: Stands, reply: ask.Reply | None, point: Point | None, why: str) -> tuple[int, str]:  # fmt: skip
    """Which row it is, and why the agent gets nothing. Two ends of one thread can be read at the same moment, and only one is told."""
    one, now = point or Point("", "", 0.0, "", 0), time.time()
    cost = (ask.MODEL, reply.tokens_in, reply.tokens_out, reply.seconds) if reply else ("", 0, 0, 0.0)  # fmt: skip
    with migration_view.writing(state, store(state), also=_DDL) as db:
        if point and not why and db.execute("SELECT 1 FROM readings WHERE thread = ? AND said > ?", (me, at)).fetchone():  # fmt: skip
            why = REMINDED
        said = now if point and not why else 0.0
        row = (at, me, its.project, provider, 1, *cost, why, *one[:5], said)  # fmt: skip
        id_ = db.execute(
            "INSERT INTO readings(at, thread, project, provider, half, model, tokens_in, tokens_out, seconds, why, kind, theirs, wrote, its, sure, said)"
            f" VALUES({', '.join('?' * len(row))})",
            row,
        ).lastrowid
        db.execute("DELETE FROM readings WHERE at < ?", (now - KEPT_S,))
    return id_ or 0, why


def _unsaid(state: Path, row: int, why: str) -> None:
    with migration_view.writing(state, store(state), also=_DDL) as db:
        db.execute("UPDATE readings SET said = 0, why = ? WHERE id = ?", (why, row))


def _last(state: Path, me: str) -> Last | None:
    with migration_view.opened(store(state)) as db:
        ask_ = "SELECT id, said, next FROM readings WHERE thread = ? AND said > 0 ORDER BY id DESC LIMIT 1"
        row = db.execute(ask_, (me,)).fetchone() if db else None
    return Last(*row) if row else None


def _settle(state: Path, last: Last, its: Stands, message: str) -> None:
    """What the agent has done after its line. It has ended a turn again."""
    since = datetime.fromtimestamp(last.at, UTC).isoformat(timespec="milliseconds")[:23]
    with _t3() as t3:
        steps = int(t3.execute(_SINCE, (its.run, since)).fetchone()[0])
    next_ = WORKED if steps else ANSWERED if message.strip() else NOT_A_WORD
    with migration_view.writing(state, store(state), also=_DDL) as db:
        db.execute("UPDATE readings SET next = ?, steps = ? WHERE id = ?", (next_, steps, last.id))  # fmt: skip


def rows(state: Path, since: float = 0) -> list[dict[str, Any]]:
    """Every end that the reader has had, the oldest first. One from before it was on in every thread says nothing of it."""
    with migration_view.opened(store(state)) as db:
        if db is None:
            return []
        found = db.execute("SELECT * FROM readings WHERE at >= ? AND half ORDER BY id", (since,))  # fmt: skip
        names = [str(one[0]) for one in found.description]
        return [{name: one for name, one in zip(names, row, strict=True) if name != "half"} for row in found]  # fmt: skip
