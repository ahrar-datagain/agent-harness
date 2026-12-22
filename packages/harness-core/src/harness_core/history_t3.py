"""What T3 holds of each thread, read whole, and the revision that says whether it has to be read again.

T3 stores every change of a message, item, request or report together with an entry in its log of changes, in one
transaction. The log has one running number, and T3's clean-up always keeps the last entry of a thread. So the number and
the id of that entry are the revision of everything the thread holds. A restored store can give a number out again, but
not with the same id.

The revision is read before the rows. A thread that changes in between is at least as new as its revision says, and the
next run sees another one. So no read has to stay open for the sake of agreement: each one ends before anything is
written, because T3 cannot tidy its file while one is open.
"""

import json
import sqlite3
from collections import defaultdict
from collections.abc import Generator, Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Final
from urllib.parse import unquote
from zoneinfo import ZoneInfo

from harness_core import history_rules, t3_runs
from harness_core.errors import HarnessError
from harness_core.history_text import (
    Entry,
    Said,
    answer_text,
    clean,
    items_of,
    key_of,
    line_of,
    question_text,
    words_of,
)

__all__ = [
    "ATTACHMENT_ONLY",
    "Thread",
    "batches",
    "known_sessions",
    "native_id",
    "read",
    "revisions",
    "source",
]

ATTACHMENT_ONLY: Final = (
    "[User attached one or more files without additional text. "
    "Respond using the conversation context and the attached files.]"
)
STILL_OPEN: Final = "still being written when this was read"
_SUBAGENT_ANSWER: Final = "answered in a subagent thread; T3 does not record by whom"
# How much one read takes: threads, messages in them, and names of changed files.
_THREADS_AT_ONCE: Final = 100
_MESSAGES_AT_ONCE: Final = 2000
_REVISIONS_AT_ONCE: Final = 500
_NAMES_AT_ONCE: Final = 500

_THREADS: Final = "orchestration_v2_projection_threads"
_MESSAGES: Final = "orchestration_v2_projection_messages"
_REQUESTS: Final = "orchestration_v2_projection_runtime_requests"
_ITEMS: Final = "orchestration_v2_projection_turn_items"
_SUBAGENTS: Final = "orchestration_v2_projection_subagents"
_PROJECTS: Final = "projection_projects"
_PROVIDERS: Final = "orchestration_v2_projection_provider_threads"
_LOG: Final = "orchestration_events"


def _texts(*names: str) -> dict[str, str]:
    return dict.fromkeys(names, "TEXT")


_COLUMNS: Final = {
    _THREADS: _texts("thread_id", "project_id", "title", "deleted_at", "payload_json"),
    _MESSAGES: {
        **_texts("message_id", "thread_id", "role", "created_at", "payload_json"),
        "streaming": "INTEGER",
    },
    _REQUESTS: _texts("runtime_request_id", "thread_id", "node_id", "kind", "status")
    | _texts("created_at", "resolved_at", "payload_json"),
    _ITEMS: _texts("turn_item_id", "thread_id", "node_id", "type", "status")
    | _texts("updated_at", "payload_json"),
    _SUBAGENTS: _texts("thread_id", "subagent_id", "child_thread_id", "completed_at")
    | _texts("payload_json"),
    _PROJECTS: _texts("project_id", "title"),
    _PROVIDERS: _texts("thread_id", "payload_json"),
    _LOG: _texts("aggregate_kind", "stream_id", "event_id") | {"sequence": "INTEGER"},
}
_INDEXES: Final = {
    _MESSAGES + "_thread_created_idx": ("thread_id", "created_at", "message_id"),
    _ITEMS + "_thread_type_idx": ("thread_id", "type", "status"),
    _ITEMS + "_node_ordinal_idx": ("node_id", "ordinal"),
    "idx_orch_events_stream_sequence": ("aggregate_kind", "stream_id", "sequence"),
}
_FUNCTIONS: Final = (
    "coalesce",
    "count",
    "instr",
    "json_extract",
    "json_group_array",
    "json_valid",
    "max",
)


def _json(row: str, *names: str) -> str:
    wanted = ", ".join(f"'$.{name}'" for name in names)
    return f"CASE WHEN json_valid({row}.payload_json) THEN json_extract({row}.payload_json, {wanted}) END"


def _quoted(names: Iterable[str]) -> str:
    return ", ".join(f"'{name}'" for name in names)


_LIVE: Final = f"SELECT thread_id FROM {_THREADS} WHERE deleted_at IS NULL"
_REVISIONS: Final = f"""
    SELECT t.thread_id, e.sequence, e.event_id, p.title
      FROM json_each(?1) k CROSS JOIN {_THREADS} t LEFT JOIN {_PROJECTS} p ON p.project_id = t.project_id
      LEFT JOIN {_LOG} e ON e.sequence = (
           SELECT max(x.sequence) FROM {_LOG} x INDEXED BY idx_orch_events_stream_sequence
            WHERE x.aggregate_kind = 'thread' AND x.stream_id = t.thread_id)
     WHERE t.thread_id = k.value AND t.deleted_at IS NULL
"""
_WEIGHTS: Final = f"""
    SELECT k.value, (SELECT count(*) FROM {_MESSAGES} m INDEXED BY {_MESSAGES}_thread_created_idx
                      WHERE m.thread_id = k.value) FROM json_each(?1) k
"""
_ABOUT: Final = f"""
    SELECT t.thread_id, t.title, p.title,
           {_json("t", "lineage.parentThreadId", "lineage.relationshipToParent", "modelSelection.instanceId", "modelSelection.model")}
      FROM json_each(?1) k CROSS JOIN {_THREADS} t LEFT JOIN {_PROJECTS} p ON p.project_id = t.project_id
     WHERE t.thread_id = k.value AND t.deleted_at IS NULL
"""
_SAID: Final = f"""
    SELECT m.thread_id, m.message_id, m.role, m.streaming, m.created_at,
           CASE WHEN instr(m.message_id, '{history_rules.REASONING}') = 0
                THEN {_json("m", "text", "createdBy", "scheduledTaskId", "attachments")} ELSE '[]' END
      FROM json_each(?1) k CROSS JOIN {_MESSAGES} m INDEXED BY {_MESSAGES}_thread_created_idx
     WHERE m.thread_id = k.value
"""
# The question is on an item, the answer in the request table. Only one of T3's paths also makes a message of it.
_ASKED: Final = f"""
    SELECT r.thread_id, r.runtime_request_id, r.kind, r.status, r.created_at, r.resolved_at,
           {_json("r", "answers", "decision", "feedback")},
           {_json("i", "questions", "prompt", "reason")}
      FROM json_each(?1) k CROSS JOIN {_REQUESTS} r LEFT JOIN {_ITEMS} i INDEXED BY {_ITEMS}_node_ordinal_idx
        ON i.node_id = r.node_id AND i.type IN ('user_input_request', 'approval_request')
       AND {_json("i", "requestId")} = r.runtime_request_id
     WHERE r.thread_id = k.value
"""
# A report is nearly always the last message of the subagent. Then the subagent's own text has it.
_REPORTED: Final = f"""
    SELECT s.thread_id, s.subagent_id, s.completed_at, {_json("s", "result", "title")},
           EXISTS(SELECT 1 FROM {_MESSAGES} m
                   WHERE m.message_id IN (
                         SELECT n.message_id FROM {_MESSAGES} n INDEXED BY {_MESSAGES}_thread_created_idx
                          WHERE n.thread_id = s.child_thread_id AND s.child_thread_id IN ({_LIVE})
                          ORDER BY n.created_at DESC, n.message_id DESC LIMIT 5)
                     AND {_json("m", "text")} = {_json("s", "result")})
      FROM json_each(?1) k CROSS JOIN {_SUBAGENTS} s
     WHERE s.thread_id = k.value AND s.completed_at IS NOT NULL
"""
_WORDS: Final = tuple(
    kind for kind in history_rules.ITEMS_READ if kind != "file_change"
)
_CARRIED: Final = f"""
    SELECT i.thread_id, i.turn_item_id, i.type, coalesce({_json("i", "startedAt")}, i.updated_at),
           CASE i.type
             WHEN 'proposed_plan' THEN {_json("i", "markdown", "streaming")}
             ELSE {_json("i", "label", "reason", "continuationPrompt", "secretStatus", "linkStatus", "handoffStatus")}
           END
      FROM json_each(?1) k CROSS JOIN {_ITEMS} i INDEXED BY {_ITEMS}_thread_type_idx
     WHERE i.thread_id = k.value AND i.type IN ({_quoted(_WORDS)})
"""
_KINDS: Final = f"""
    SELECT i.thread_id, i.type, count(*)
      FROM json_each(?1) k CROSS JOIN {_ITEMS} i INDEXED BY {_ITEMS}_thread_type_idx
     WHERE i.thread_id = k.value
       AND i.type NOT IN ({_quoted((*history_rules.ITEMS_READ, *history_rules.ITEMS_OUT))})
     GROUP BY i.thread_id, i.type
"""
# A name on an item does not change once the item is done. So only rows above the last known one are read.
_NAMED: Final = f"""
    SELECT i.thread_id, i.rowid, i.status
      FROM json_each(?1) k CROSS JOIN {_ITEMS} i INDEXED BY {_ITEMS}_thread_type_idx
     WHERE i.thread_id = json_extract(k.value, '$[0]') AND i.type = 'file_change'
       AND i.rowid > json_extract(k.value, '$[1]')
"""
_NAMES: Final = f"""
    SELECT i.thread_id, i.updated_at, {_json("i", "fileName")},
           (SELECT json_group_array(json_extract(c.value, '$.path'))
              FROM json_each(CASE WHEN json_valid(i.payload_json) THEN i.payload_json ELSE '{{}}' END, '$.changes') c)
      FROM json_each(?1) k CROSS JOIN {_ITEMS} i WHERE i.rowid = k.value
"""
_DONE: Final = frozenset({"cancelled", "completed", "failed", "interrupted"})
# Which sessions of Codex and Claude T3 knows, by their own ids, and whether the thread is deleted.
_SESSIONS: Final = f"""
    SELECT {_json("s", "nativeThreadRef.nativeId")}, s.thread_id, t.thread_id IS NULL OR t.deleted_at IS NOT NULL
      FROM {_PROVIDERS} s LEFT JOIN {_THREADS} t ON t.thread_id = s.thread_id
"""


def _decode(raw: bytes) -> str:
    return raw.decode("utf-8", "replace")


@contextmanager
def source() -> Generator[sqlite3.Connection]:
    """T3's file, read-only, limited to the columns and functions the statements here need."""
    with t3_runs.table_reader(
        _COLUMNS, _INDEXES, functions=_FUNCTIONS, rowids=(_ITEMS,)
    ) as db:
        db.text_factory = _decode
        yield db


@contextmanager
def _reading() -> Generator[sqlite3.Connection]:
    try:
        with source() as db:
            yield db
    except sqlite3.Error as exc:
        busy = getattr(exc, "sqlite_errorcode", 0) & 0xFF in (
            sqlite3.SQLITE_BUSY,
            sqlite3.SQLITE_LOCKED,
        )
        raise HarnessError(
            "history_source_busy" if busy else "history_source_failed",
            detail={"sqlite": getattr(exc, "sqlite_errorname", None) or "none"},
        ) from None


def _ask(statement: str, what: Sequence[object] = ()) -> list[tuple[Any, ...]]:
    """One read of its own. It has ended when this returns."""
    with _reading() as db:
        return db.execute(statement, (json.dumps(what),) if what else ()).fetchall()


def _parts[T](whole: Sequence[T], size: int) -> Iterator[Sequence[T]]:
    return (whole[n : n + size] for n in range(0, len(whole), size))


# --- what has changed ----------------------------------------------------------------------------------------------


def revisions(tids: Iterable[str] | None = None) -> dict[str, list[Any]]:
    """The revision of every thread that is not deleted, or of those in ``tids``. A project's title is in no thread's
    log, so it belongs to it."""
    live = sorted(tids if tids is not None else (row[0] for row in _ask(_LIVE)))
    found: dict[str, list[Any]] = {}
    for some in _parts(live, _REVISIONS_AT_ONCE):
        for tid, number, event, project in _ask(_REVISIONS, some):
            found[tid] = [number, key_of(str(event)), key_of(str(project))]
    return found


def known_sessions() -> dict[str, dict[str, bool]]:
    """T3's threads for each session it knows, and whether the thread is deleted."""
    found: defaultdict[str, dict[str, bool]] = defaultdict(dict)
    for native, tid, gone in _ask(_SESSIONS):
        if native:
            found[native][tid] = bool(gone)
    return found


def batches(tids: Iterable[str]) -> Iterator[list[str]]:
    """The threads in groups that one short read can take. A thread larger than that is a group of its own."""
    group: list[str] = []
    size = 0
    for some in _parts(sorted(tids), _REVISIONS_AT_ONCE):
        weights: dict[str, int] = dict(_ask(_WEIGHTS, some))
        for tid, weight in ((tid, weights[tid]) for tid in some):
            if group and (
                len(group) == _THREADS_AT_ONCE or size + weight > _MESSAGES_AT_ONCE
            ):
                yield group
                group, size = [], 0
            group.append(tid)
            size += weight
    if group:
        yield group


# --- reading threads -----------------------------------------------------------------------------------------------

_OUTCOMES: Final = {
    "accept": "Approved",
    "acceptForSession": "Approved for this session",
    "decline": "Declined",
    "cancel": "Cancelled",
}


@dataclass(slots=True)
class Thread:
    said: Said
    # The row up to which the names of changed files are taken.
    names: int = 0
    child: bool = False
    messages: dict[str, str] = field(default_factory=dict[str, str])


def native_id(message: str) -> str:
    """The id the session itself gave a message, if T3's id holds it."""
    return unquote(message).partition(":native-item:")[2]


def read(
    tids: Sequence[str], names: dict[str, int], zone: ZoneInfo
) -> dict[str, Thread]:
    """Everything these threads hold. ``names`` says from which row on the names of changed files are new."""
    with _reading() as db:
        what = (json.dumps(tids),)
        about = db.execute(_ABOUT, what).fetchall()
        said = db.execute(_SAID, what).fetchall()
        asked = db.execute(_ASKED, what).fetchall()
        reported = db.execute(_REPORTED, what).fetchall()
        carried = db.execute(_CARRIED, what).fetchall()
        kinds = db.execute(_KINDS, what).fetchall()
        after = (json.dumps([(tid, names.get(tid, 0)) for tid in tids]),)
        rows = db.execute(_NAMED, after).fetchall()
    reader = _Reader(zone, names)
    for row in about:
        reader.about(*row)
    for row in sorted(said, key=lambda row: (row[4], row[1])):
        reader.message(*row)
    for row in sorted(asked, key=lambda row: (row[4], row[1])):
        reader.request(*row)
    for row in sorted(reported, key=lambda row: (row[2], row[1])):
        reader.report(*row)
    for row in sorted(carried, key=lambda row: (row[3], row[1])):
        reader.item(*row)
    for tid, kind, count in kinds:
        reader.found[tid].said.unknown[kind] += count
    reader.names(rows)
    return reader.found


class _Reader:
    """Turns the rows of some threads into pieces. A row without a thread was added while this was read."""

    def __init__(self, zone: ZoneInfo, names: dict[str, int]) -> None:
        self.zone, self.known = zone, names
        self.found: dict[str, Thread] = {}

    def about(self, tid: str, title: object, project: object, raw: str | None) -> None:
        parent, relation, instance, model = json.loads(raw) if raw else (None,) * 4
        meta = {
            "project": line_of(project, "no project"),
            "thread": line_of(tid),
            "parent": line_of(parent),
            "agent": "/".join(filter(None, (line_of(instance), line_of(model)))),
        }
        said = Said(
            tid, line_of(title, "untitled"), {k: v for k, v in meta.items() if v}
        )
        self.found[tid] = Thread(said, self.known.get(tid, 0), relation == "subagent")

    def _add(
        self, thread: Thread, origin: str, kind: str, at: str, who: str, text: str
    ) -> Entry:
        when = datetime.fromisoformat(at).astimezone(self.zone)
        entry = Entry(key_of(origin), when, who, clean(text))
        entry.kind, entry.origin = kind, origin
        # In a subagent's thread T3 marks every answer as the user's, even if an agent gave it.
        if (
            who == "Owner"
            and thread.child
            and (kind != "message" or origin.startswith("async-answer:"))
        ):
            entry.about["note"] = _SUBAGENT_ANSWER
        thread.said.day(when.date()).entries.append(entry)
        return entry

    def _leave(self, thread: Thread, at: str, why: str) -> None:
        day = datetime.fromisoformat(at).astimezone(self.zone).date()
        thread.said.day(day).left_out[why] += 1

    def _broken(self, thread: Thread, at: str) -> None:
        thread.said.broken += 1
        self._leave(thread, at, "unreadable")

    def message(
        self, tid: str, mid: str, role: str, streaming: int, at: str, raw: str | None
    ) -> None:
        thread = self.found.get(tid)
        if thread is None:
            return
        if raw is None:
            self._broken(thread, at)
            return
        if raw == "[]":
            self._leave(thread, at, "reasoning")
            return
        text, by, schedule, attached = json.loads(raw)
        names = filter(None, (line_of(a.get("name")) for a in items_of(attached)))
        parts = [f"[attached: {name}]" for name in names]
        if isinstance(text, str) and text.strip() and text != ATTACHMENT_ONLY:
            parts.insert(0, text)
        if not parts:
            self._leave(thread, at, "empty")
            return
        who = history_rules.who(role, by, schedule)
        words = "\n".join(parts)
        entry = self._add(thread, mid, "message", at, who, words)
        thread.messages[mid] = words
        if streaming:
            # When T3 finishes it, the thread has another revision and is read again.
            entry.open = True
            entry.about["note"] = STILL_OPEN
            thread.said.open += 1

    def request(
        self,
        tid: str,
        rid: str,
        kind: str,
        status: str,
        created: str,
        resolved: str | None,
        reply: str | None,
        asked: str | None,
    ) -> None:
        thread = self.found.get(tid)
        if thread is None:
            return
        if reply is None or asked is None:
            self._broken(thread, created)
            return
        answers, decision, feedback = json.loads(reply)
        questions, prompt, reason = json.loads(asked)
        choice = kind == "user_input"
        what = (
            question_text(questions)
            if choice
            else "\n".join(
                filter(None, (line_of(kind), words_of(prompt), words_of(reason)))
            )
        )
        label = "Question" if choice else "Approval"
        self._add(thread, f"request:{rid}", label.lower(), created, label, what)
        if resolved is None:
            return
        if choice and answers:
            # The message that repeats an answer can be empty or say something else. Only its words prove the copy.
            message = thread.messages.get(f"async-answer:{rid}", "")
            if all(words_of(value) in message for value in answers.values()):
                self._leave(thread, resolved, "same as a message")
                return
            text, who = answer_text(questions, answers), "Owner"
        elif decision or feedback:
            outcome = _OUTCOMES.get(str(decision), words_of(decision) or "Answered")
            text = "\n".join(filter(None, (outcome, words_of(feedback), "", what)))
            who = "Owner"
        else:
            text, who = f"Not answered: {line_of(status)}\n{what}", "System"
        form = "answer" if choice else "outcome"
        self._add(thread, f"answer:{rid}", form, resolved, who, text)

    def report(self, tid: str, sid: str, at: str, raw: str | None, told: int) -> None:
        thread = self.found.get(tid)
        if thread is None:
            return
        if raw is None:
            self._broken(thread, at)
            return
        result, title = json.loads(raw)
        if not isinstance(result, str) or not result.strip():
            self._leave(thread, at, "empty")
        elif told or result in thread.messages.values():
            self._leave(thread, at, "same as a message")
        else:
            head = f"{line_of(title)}\n" if title else ""
            self._add(thread, sid, "report", at, "Report", head + result)

    def item(self, tid: str, iid: str, kind: str, at: str, raw: str | None) -> None:
        thread = self.found.get(tid)
        if thread is None:
            return
        if raw is None:
            self._broken(thread, at)
            return
        first, *more = json.loads(raw)
        if kind == "proposed_plan":
            self._add(thread, iid, "plan", at, "Plan", words_of(first))
        else:
            words = (kind.replace("_", " "), words_of(first), *map(words_of, more))
            text = "\n".join(filter(None, words))
            self._add(thread, iid, "request", at, "Question", text)

    def names(self, rows: list[tuple[str, int, str]]) -> None:
        """Read the names of changed files, a few hundred at a time: beside a name an item holds the whole change."""
        waiting = {tid for tid, _, status in rows if status not in _DONE}
        for tid, row, _ in rows:
            # A name of a change at work can still come, so then all of the thread's new rows are read again next time.
            if (thread := self.found.get(tid)) and tid not in waiting:
                thread.names = max(thread.names, row)
        for some in _parts([row for _, row, _ in rows], _NAMES_AT_ONCE):
            for tid, at, one, several in _ask(_NAMES, some):
                if thread := self.found.get(tid):
                    paths = [line_of(p) for p in json.loads(several)]
                    when = datetime.fromisoformat(at).astimezone(self.zone)
                    thread.said.day(when.date()).files.update(
                        filter(None, paths or [line_of(one)])
                    )
