"""What was said, kept as plain text: one file per thread and day, and one per day with only the owner's words.

T3 keeps every message in one large database beside command output that is many times larger. `write` reads a day with a
fixed number of statements, removes secrets and writes `YYYY/MM/DD/<time>-<project>-<title>-<key>.md`. It takes the
messages, the questions put to the owner with their answers, approvals with their outcome, plans, and reports that exist
nowhere else. `history_sessions` reads what was said outside T3, which is written in the same form. `history_rules` says
what stays out. `find` searches the files.

Four rules hold for every run:

- A file belongs to a thread and a day. Its name is fixed when it is first written, so a new title changes the text and
  never makes a second file.
- A day never becomes shorter. What T3 no longer has stays in the text and is reported once (`Report.kept`).
- Beside the text, `lists/` holds one list per thread: the origin, kind and time of each piece, the digest of its text as
  written, how many pieces were left out and why, and the version of the rules. A later proof compares with that list.
- Nothing is skipped in silence. A run covers the last seven days again, because T3 also changes rows late. A message
  that is still open and a file that cannot be read hold the date from which the next run starts. For all older days a
  run counts what T3 holds against the lists and reads each day on which T3 has more. That also makes the first run
  write everything, and a stopped run go on.
"""

import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tomllib
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Callable, Generator, Iterable, Iterator, Sequence
from compression import zstd
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Final, NamedTuple, cast
from zoneinfo import ZoneInfo

from harness_core import fs, history_rules, history_sessions, paths, t3_runs
from harness_core.errors import HarnessError
from harness_core.files import (
    JSON,
    atomic_write,
    ensure_private_dir,
    exclusive_lock,
    read_state,
    update_state,
)
from harness_core.history_rules import Redactor
from harness_core.history_sessions import Homes, Session, Typed
from harness_core.history_text import (
    Doc,
    Entry,
    answer_text,
    clean,
    items_of,
    key_of,
    line_of,
    merge,
    parse,
    project_of,
    question_text,
    render,
    words_of,
)

__all__ = [
    "ATTACHMENT_ONLY",
    "BUSY",
    "CONTENT_NOTE",
    "OWNER_FILE",
    "Hit",
    "Kept",
    "Page",
    "Report",
    "Settings",
    "at_work",
    "find",
    "forget",
    "record",
    "settings",
    "source",
    "status",
    "write",
]

OWNER_FILE: Final = "_owner.md"
# T3 or another run is at work. The same command succeeds a little later.
BUSY: Final = ("history_source_busy", "state_lock_busy")
CONTENT_NOTE: Final = (
    "This text may hold client data, and passwords somebody typed in a sentence. "
    "Use it here. Do not copy it into tickets, commits, pages or messages."
)
ATTACHMENT_ONLY: Final = (
    "[User attached one or more files without additional text. "
    "Respond using the conversation context and the attached files.]"
)
_STATE: Final = "state.json"
_LISTS: Final = "lists"
_SOURCES: Final = "sources.json"
_BY_T3: Final = "run by T3"
# T3 changes a row late: a reply that ran past midnight, a question answered days later, a repair after a restart.
_LOOK_BACK: Final = timedelta(days=7)
# T3 finishes a message within minutes. One that is still open after this was abandoned: write it as it is.
_OPEN_FOR: Final = timedelta(days=2)
_OUTSIDE: Final = ("codex:", "claude:")
_SUBAGENT_ANSWER: Final = "answered in a subagent thread; T3 does not record by whom"

_THREADS: Final = "orchestration_v2_projection_threads"
_MESSAGES: Final = "orchestration_v2_projection_messages"
_REQUESTS: Final = "orchestration_v2_projection_runtime_requests"
_ITEMS: Final = "orchestration_v2_projection_turn_items"
_SUBAGENTS: Final = "orchestration_v2_projection_subagents"
_PROJECTS: Final = "projection_projects"
_PROVIDERS: Final = "orchestration_v2_projection_provider_threads"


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
    _ITEMS: _texts("turn_item_id", "thread_id", "node_id", "type", "updated_at")
    | _texts("payload_json"),
    _SUBAGENTS: _texts("thread_id", "subagent_id", "completed_at", "payload_json"),
    _PROJECTS: _texts("project_id", "title"),
    _PROVIDERS: _texts("thread_id", "payload_json"),
}
_INDEXES: Final = {
    _MESSAGES + "_thread_created_idx": ("thread_id", "created_at", "message_id"),
    _ITEMS + "_thread_type_idx": ("thread_id", "type", "status"),
    _ITEMS + "_node_ordinal_idx": ("node_id", "ordinal"),
}
_FUNCTIONS: Final = ("json_extract", "json_valid", "instr", "coalesce", "count", "max")


def _json(row: str, *names: str) -> str:
    wanted = ", ".join(f"'$.{name}'" for name in names)
    return f"CASE WHEN json_valid({row}.payload_json) THEN json_extract({row}.payload_json, {wanted}) END"


def _quoted(names: Sequence[str]) -> str:
    return ", ".join(f"'{name}'" for name in names)


_ABOUT: Final = f"""
    SELECT t.thread_id, t.title, p.title,
           {_json("t", "lineage.parentThreadId", "lineage.relationshipToParent", "modelSelection.instanceId", "modelSelection.model")}
      FROM {_THREADS} t LEFT JOIN {_PROJECTS} p ON p.project_id = t.project_id
     WHERE t.deleted_at IS NULL
"""
# Every thread is asked for the day through the index. The thread's own `updated_at` can be older than its newest
# message, so choosing threads by it would lose messages.
_SAID: Final = f"""
    SELECT m.thread_id, m.message_id, m.role, m.streaming, m.created_at,
           CASE WHEN instr(m.message_id, '{history_rules.REASONING}') = 0
                THEN {_json("m", "text", "createdBy", "scheduledTaskId", "attachments")} ELSE '[]' END
      FROM {_THREADS} t CROSS JOIN {_MESSAGES} m INDEXED BY {_MESSAGES}_thread_created_idx
     WHERE t.deleted_at IS NULL AND m.thread_id = t.thread_id AND m.created_at >= ?1 AND m.created_at < ?2
"""
# The question is on an item, the answer in the request table. Only one of T3's paths also makes a message of it.
_ASKED: Final = f"""
    SELECT r.thread_id, r.runtime_request_id, r.kind, r.status, r.created_at, r.resolved_at,
           {_json("r", "answers", "decision", "feedback")},
           {_json("i", "questions", "prompt", "reason")},
           EXISTS(SELECT 1 FROM {_MESSAGES} m WHERE m.message_id = 'async-answer:' || r.runtime_request_id)
      FROM {_REQUESTS} r LEFT JOIN {_ITEMS} i INDEXED BY {_ITEMS}_node_ordinal_idx
        ON i.node_id = r.node_id AND i.type IN ('user_input_request', 'approval_request')
       AND {_json("i", "requestId")} = r.runtime_request_id
     WHERE (r.created_at >= ?1 AND r.created_at < ?2) OR (r.resolved_at >= ?1 AND r.resolved_at < ?2)
"""
_REPORTED: Final = f"""
    SELECT s.thread_id, s.subagent_id, s.completed_at, {_json("s", "result", "title")}
      FROM {_SUBAGENTS} s WHERE s.completed_at >= ?1 AND s.completed_at < ?2
"""
# T3 has no index by time on its items. Rows are added in order, so the first row of a day is found by halving. A row
# that was changed later only moves the answer to an earlier row, which reads more and misses nothing.
_EARLY: Final = f"""(SELECT i.updated_at FROM {_ITEMS} i WHERE i.rowid >= (low + high) / 2
                      ORDER BY i.rowid LIMIT 1) < ?1"""
_FIRST_ROW: Final = f"""
    WITH RECURSIVE half(low, high) AS (
      SELECT 1, (SELECT max(rowid) FROM {_ITEMS})
      UNION ALL
      SELECT CASE WHEN {_EARLY} THEN (low + high) / 2 + 1 ELSE low END,
             CASE WHEN {_EARLY} THEN high ELSE (low + high) / 2 END
        FROM half WHERE low < high)
    SELECT max(low) FROM half
"""
_CARRIED: Final = f"""
    SELECT * FROM (
      SELECT i.thread_id, i.turn_item_id, i.type,
             CASE i.type WHEN 'file_change' THEN i.updated_at
                         ELSE coalesce({_json("i", "startedAt")}, i.updated_at) END AS at,
             CASE i.type
               WHEN 'file_change' THEN {_json("i", "fileName", "changes")}
               WHEN 'proposed_plan' THEN {_json("i", "markdown", "streaming")}
               ELSE {_json("i", "label", "reason", "continuationPrompt", "secretStatus", "linkStatus", "handoffStatus")}
             END
        FROM json_each(?1) k CROSS JOIN {_ITEMS} i INDEXED BY {_ITEMS}_thread_type_idx
       WHERE i.thread_id = k.value AND i.type IN ({_quoted(history_rules.ITEMS_READ)}) AND i.rowid >= ?4
    ) WHERE at >= ?2 AND at < ?3
"""
_LIVE: Final = f"(SELECT thread_id FROM {_THREADS} WHERE deleted_at IS NULL)"
# What T3 holds of each thread before an instant. The number of rows is compared with the lists.
_HELD: Final = f"""
    SELECT m.thread_id, count(*) FROM {_THREADS} t CROSS JOIN {_MESSAGES} m INDEXED BY {_MESSAGES}_thread_created_idx
     WHERE t.deleted_at IS NULL AND m.thread_id = t.thread_id AND m.created_at < ?1 GROUP BY m.thread_id
     UNION ALL
    SELECT thread_id, count(*) FROM {_REQUESTS} WHERE created_at < ?1 AND thread_id IN {_LIVE} GROUP BY thread_id
     UNION ALL
    SELECT thread_id, count(*) FROM {_REQUESTS} WHERE resolved_at < ?1 AND thread_id IN {_LIVE} GROUP BY thread_id
     UNION ALL
    SELECT thread_id, count(*) FROM {_SUBAGENTS} WHERE completed_at < ?1 AND thread_id IN {_LIVE} GROUP BY thread_id
"""
_HELD_AT: Final = f"""
    SELECT m.thread_id, m.created_at
      FROM json_each(?2) k CROSS JOIN {_MESSAGES} m INDEXED BY {_MESSAGES}_thread_created_idx
     WHERE m.thread_id = k.value AND m.created_at < ?1
     UNION ALL
    SELECT thread_id, created_at FROM {_REQUESTS} WHERE created_at < ?1 AND thread_id IN (SELECT value FROM json_each(?2))
     UNION ALL
    SELECT thread_id, resolved_at FROM {_REQUESTS} WHERE resolved_at < ?1 AND thread_id IN (SELECT value FROM json_each(?2))
     UNION ALL
    SELECT thread_id, completed_at FROM {_SUBAGENTS} WHERE completed_at < ?1 AND thread_id IN (SELECT value FROM json_each(?2))
"""
# Which sessions of Codex and Claude T3 knows, by their own ids, and whether the thread is deleted.
_KNOWN: Final = f"""
    SELECT {_json("s", "nativeThreadRef.nativeId")}, s.thread_id, t.thread_id IS NULL OR t.deleted_at IS NOT NULL
      FROM {_PROVIDERS} s LEFT JOIN {_THREADS} t ON t.thread_id = s.thread_id
"""
_UNKNOWN: Final = f"""
    SELECT i.type, count(*) FROM json_each(?1) k CROSS JOIN {_ITEMS} i INDEXED BY {_ITEMS}_thread_type_idx
     WHERE i.thread_id = k.value
       AND i.type NOT IN ({_quoted((*history_rules.ITEMS_READ, *history_rules.ITEMS_OUT))})
     GROUP BY i.type
"""


# --- settings ------------------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Settings:
    root: Path
    zone: ZoneInfo
    # The project whose lead hears of a failed night, and the hour of the nightly run in the owner's zone.
    report_to: Path | None = None
    nightly: time = time(6)


def settings() -> Settings:
    """`history.toml` in the harness's configuration folder. `time_zone` is required, because it decides where a day
    ends and cannot change once text exists. `dir`, `report_to` and `nightly` are optional."""
    where = paths.resolve()
    file = where.history_toml
    try:
        doc = tomllib.loads(file.read_bytes().decode("utf-8"))
    except FileNotFoundError:
        doc = {}
    except OSError, ValueError:
        raise HarnessError("history_config_invalid", paths=[file]) from None
    name = doc.pop("time_zone", None)
    folder = doc.pop("dir", None)
    project, hour = doc.pop("report_to", None), doc.pop("nightly", "06:00")
    if name is None:
        raise HarnessError("history_zone_unset", paths=[file])
    root = where.state / "history"
    try:
        if doc or not isinstance(name, str):
            raise ValueError
        zone = ZoneInfo(name)
        if folder is not None:
            root = Path(folder).expanduser()
            if not root.is_absolute():
                raise ValueError
        report_to = None if project is None else Path(project).expanduser()
        if report_to is not None and not report_to.is_absolute():
            raise ValueError
        if not re.fullmatch(r"\d\d:\d\d", hour):
            raise ValueError
        nightly = time.fromisoformat(hour)
    except OSError, TypeError, ValueError, KeyError, RuntimeError:
        raise HarnessError("history_config_invalid", paths=[file]) from None
    return Settings(root, zone, report_to, nightly)


# --- reading T3 ----------------------------------------------------------------------------------------------------


@dataclass(slots=True)
class _Day:
    threads: dict[str, Doc] = field(default_factory=dict[str, Doc])
    owner: list[Entry] = field(default_factory=list[Entry])
    unfinished: int = 0
    broken: int = 0
    unknown: Counter[str] = field(default_factory=Counter[str])


def _decode(raw: bytes) -> str:
    return raw.decode("utf-8", "replace")


@contextmanager
def source() -> Generator[sqlite3.Connection]:
    """T3's file, read-only, limited to the columns and functions the statements here need."""
    with t3_runs.table_reader(
        _COLUMNS,
        _INDEXES,
        functions=_FUNCTIONS,
        rowids=(_ITEMS,),
        queries=("half",),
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


def _instant(day: date, zone: ZoneInfo) -> str:
    start = datetime.combine(day, time(), zone).astimezone(UTC)
    return start.strftime("%Y-%m-%dT%H:%M:%S.000Z")


_OUTCOMES: Final = {
    "accept": "Approved",
    "acceptForSession": "Approved for this session",
    "decline": "Declined",
    "cancel": "Cancelled",
}


class _Reading:
    """One day of T3 as documents, built from the rows of one read snapshot."""

    def __init__(self, day: date, config: Settings, redact: Redactor) -> None:
        self.day, self.zone, self.redact = day, config.zone, redact
        self.window = (
            _instant(day, self.zone),
            _instant(day + timedelta(1), self.zone),
        )
        self.about: dict[str, tuple[object, ...]] = {}
        self.result = _Day()

    def inside(self, instant: object) -> bool:
        return isinstance(instant, str) and self.window[0] <= instant < self.window[1]

    def doc(self, tid: str) -> Doc:
        if tid not in self.result.threads:
            title, project, raw = self.about[tid]
            parent, _, instance, model = (
                json.loads(cast(str, raw)) if raw else (None,) * 4
            )
            meta = {
                "project": self.redact(line_of(project, "no project")),
                "thread": line_of(tid),
                "parent": line_of(parent),
                "agent": "/".join(filter(None, (line_of(instance), line_of(model)))),
                "day": f"{self.day} {self.zone.key}",
            }
            self.result.threads[tid] = Doc(
                self.redact(line_of(title, "untitled")),
                {k: v for k, v in meta.items() if v},
            )
        return self.result.threads[tid]

    def add(
        self, tid: str, origin: str, kind: str, at: str, who: str, text: str
    ) -> None:
        doc = self.doc(tid)
        when = datetime.fromisoformat(at).astimezone(self.zone)
        entry = Entry(key_of(origin), when, who, self.redact(clean(text)))
        entry.kind, entry.origin = kind, origin
        doc.entries.append(entry)
        if who == "Owner":
            raw = cast(str | None, self.about[tid][2])
            child = raw is not None and json.loads(raw)[1] == "subagent"
            about = {
                "in": f"{doc.about['project']} / {doc.title}",
                "thread": doc.about["thread"],
            }
            if child and (kind != "message" or origin.startswith("async-answer:")):
                about["note"] = entry.about["note"] = _SUBAGENT_ANSWER
            self.result.owner.append(Entry(entry.key, when, who, entry.text, about))

    def messages(self, rows: list[tuple[Any, ...]], now: datetime) -> None:
        for tid, mid, role, streaming, created, payload in rows:
            if tid not in self.about:
                continue
            self.doc(tid).rows += 1
            if payload is None:
                self.result.broken += 1
                self.doc(tid).left_out["unreadable"] += 1
                continue
            if payload == "[]":
                self.doc(tid).left_out["reasoning"] += 1
                continue
            if streaming and now - datetime.fromisoformat(created) < _OPEN_FOR:
                self.result.unfinished += 1
                self.doc(tid).left_out["unfinished"] += 1
                continue
            text, by, schedule, attached = json.loads(payload)
            names = filter(None, (line_of(a.get("name")) for a in items_of(attached)))
            parts = [f"[attached: {name}]" for name in names]
            if isinstance(text, str) and text.strip() and text != ATTACHMENT_ONLY:
                parts.insert(0, text)
            if parts:
                who = history_rules.who(role, by, schedule)
                self.add(tid, mid, "message", created, who, "\n".join(parts))
            else:
                self.doc(tid).left_out["empty"] += 1

    def requests(self, rows: list[tuple[Any, ...]]) -> None:
        for tid, rid, kind, status, created, resolved, reply, asked, is_message in rows:
            if tid not in self.about:
                continue
            self.doc(tid).rows += self.inside(created) + self.inside(resolved)
            if reply is None or asked is None:
                self.result.broken += 1
                self.doc(tid).left_out["unreadable"] += 1
                continue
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
            if self.inside(created):
                label = "Question" if choice else "Approval"
                self.add(tid, f"request:{rid}", label.lower(), created, label, what)
            if not self.inside(resolved):
                continue
            if choice and answers:
                if is_message:
                    self.doc(tid).left_out["same as a message"] += 1
                    continue
                text, who = answer_text(questions, answers), "Owner"
            elif decision or feedback:
                outcome = _OUTCOMES.get(str(decision), words_of(decision) or "Answered")
                text = "\n".join(filter(None, (outcome, words_of(feedback), "", what)))
                who = "Owner"
            else:
                text, who = f"Not answered: {line_of(status)}\n{what}", "System"
            self.add(
                tid,
                f"answer:{rid}",
                "answer" if choice else "outcome",
                resolved,
                who,
                text,
            )

    def reports(self, rows: list[tuple[Any, ...]]) -> None:
        """A report is nearly always the subagent's last message. Only what is not is written in the parent's text."""
        said = {e.digest() for doc in self.result.threads.values() for e in doc.entries}
        for tid, sid, at, payload in rows:
            if tid not in self.about:
                continue
            self.doc(tid).rows += 1
            if payload is None:
                self.result.broken += 1
                self.doc(tid).left_out["unreadable"] += 1
                continue
            result, title = json.loads(payload)
            text = self.redact(clean(result)) if isinstance(result, str) else ""
            if not text.strip():
                self.doc(tid).left_out["empty"] += 1
            elif hashlib.sha256(text.encode()).hexdigest() in said:
                self.doc(tid).left_out["same as a message"] += 1
            else:
                head = f"{line_of(title)}\n" if title else ""
                self.add(tid, sid, "report", at, "Report", head + result)

    def items(self, rows: list[tuple[Any, ...]]) -> None:
        for tid, iid, kind, at, payload in rows:
            if payload is None:
                self.result.broken += 1
                self.doc(tid).left_out["unreadable"] += 1
                continue
            first, second, *more = json.loads(payload)
            if kind == "file_change":
                several = [line_of(change.get("path")) for change in items_of(second)]
                self.doc(tid).files.update(filter(None, several or [line_of(first)]))
            elif kind == "proposed_plan":
                self.add(tid, iid, "plan", at, "Plan", words_of(first))
            else:
                words = (
                    kind.replace("_", " "),
                    words_of(first),
                    words_of(second),
                    *map(words_of, more),
                )
                self.add(
                    tid, iid, "request", at, "Question", "\n".join(filter(None, words))
                )


def _read_day(
    day: date,
    config: Settings,
    now: datetime,
    forgotten: set[str],
    redact: Redactor,
    *,
    new: bool = True,
) -> _Day:
    """``new`` is false for a day that an earlier run has written whole. Its words are read again, because they can
    change. The names of changed files cannot, and a kind this version does not know was reported then."""
    reading = _Reading(day, config, redact)
    early = _instant(day - timedelta(1), config.zone)
    carried: list[tuple[Any, ...]] = []
    unknown: list[tuple[str, int]] = []
    with _reading() as db:
        about = db.execute(_ABOUT).fetchall()
        said = db.execute(_SAID, reading.window).fetchall()
        asked = db.execute(_ASKED, reading.window).fetchall()
        active = json.dumps(sorted({row[0] for row in (*said, *asked)}))
        reported = db.execute(_REPORTED, reading.window).fetchall()
        if new:
            row = db.execute(_FIRST_ROW, (early,)).fetchone()[0] or 0
            carried = db.execute(_CARRIED, (active, *reading.window, row)).fetchall()
            unknown = db.execute(_UNKNOWN, (active,)).fetchall()
    reading.about = {t: tuple(rest) for t, *rest in about if key_of(t) not in forgotten}
    reading.messages(sorted(said, key=lambda row: (row[4], row[1])), now)
    reading.requests(sorted(asked, key=lambda row: (row[4], row[1])))
    reading.reports(sorted(reported, key=lambda row: (row[2], row[1])))
    reading.items([row for row in carried if row[0] in reading.about])
    reading.result.unknown.update(dict(unknown))
    for doc in reading.result.threads.values():
        doc.entries.sort(key=lambda e: e.at.timestamp())
    reading.result.owner.sort(key=lambda e: e.at.timestamp())
    return reading.result


# --- the list of what went in --------------------------------------------------------------------------------------


def _list_path(root: Path, key: str) -> Path:
    return root / _LISTS / key[:2] / f"{key}.json"


def _read_list(root: Path, key: str) -> dict[str, Any]:
    path = _list_path(root, key)
    try:
        found = read_state(path)
        if isinstance(found, dict) and isinstance(found.get("days", {}), dict):
            return cast(dict[str, Any], found)
    except HarnessError as exc:
        if exc.code != "state_file_invalid":
            raise
    raise _Unreadable(path)


def _days_in(root: Path, key: str) -> dict[str, dict[str, Any]]:
    return cast(dict[str, dict[str, Any]], _read_list(root, key).get("days", {}))


def _listed(
    doc: Doc, path: Path | None, before: dict[str, Any], gone: int
) -> dict[str, JSON]:
    """The day's part of a thread's list. A piece that only the text still has keeps what the list knew about it.
    ``path`` is ``None`` if all that T3 holds of the day stays out of the text."""
    known = {e["key"]: e for e in before.get("entries", ())}
    entries: list[JSON] = []
    for e in doc.entries:
        if e.origin is None:
            entries.append(known.get(e.key) or {"key": e.key, "digest": e.digest()})
        else:
            entries.append(
                {
                    "key": e.key,
                    "id": clean(e.origin),
                    "kind": e.kind,
                    "who": e.who,
                    "at": e.at.astimezone(UTC).isoformat(timespec="milliseconds"),
                    "digest": e.digest(),
                }
            )
    return {
        "file": path.name if path else None,
        "rows": doc.rows,
        "rules": history_rules.VERSION,
        "entries": entries,
        "left_out": dict(sorted(doc.left_out.items())),
        "gone": gone,
    }


# --- writing -------------------------------------------------------------------------------------------------------


class Kept(NamedTuple):
    """A thread and day of which T3 now has fewer pieces than the text."""

    path: Path
    text: int
    t3: int


@dataclass(slots=True)
class Report:
    days: int = 0
    days_left: int = 0
    files_left: int = 0
    # Older days of which T3 still holds more, counted anew after the run.
    missing: int = 0
    stopped: bool = False
    pieces: int = 0
    written: int = 0
    unchanged: int = 0
    unfinished: int = 0
    broken_rows: int = 0
    kept: list[Kept] = field(default_factory=list[Kept])
    unreadable: list[Path] = field(default_factory=list[Path])
    unknown: dict[str, int] = field(default_factory=dict[str, int])
    secrets: dict[str, int] = field(default_factory=dict[str, int])
    # What became of each session file, and of each typed prompt that this run looked at.
    sessions: Counter[str] = field(default_factory=Counter[str])
    prompts: Counter[str] = field(default_factory=Counter[str])

    @property
    def ok(self) -> bool:
        return not (self.unreadable or self.broken_rows or self.unknown or self.missing)

    @property
    def whole(self) -> bool:
        """The text has everything the sources hold, apart from what is named as unreadable or unknown."""
        return not (self.stopped or self.missing)


def _slug(text: str, width: int) -> str:
    plain = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", plain.lower()).strip("-")[:width].strip("-")


def _folder(root: Path, day: date) -> Path:
    return root / f"{day:%Y}" / f"{day:%m}" / f"{day:%d}"


_NAME: Final = re.compile(r".*-([0-9a-f]{12})\.md")


def _existing(folder: Path) -> dict[str, Path]:
    """The day's files by the key of their thread."""
    if not folder.is_dir():
        return {}
    named = ((_NAME.fullmatch(p.name), p) for p in sorted(folder.iterdir()))
    return {m[1]: p for m, p in named if m}


def _bytes(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _load(path: Path, day: date, zone: ZoneInfo) -> Doc | None:
    data = _bytes(path)
    return None if data is None else parse(data, day, zone)


class _Unreadable(Exception):
    """A file that is not as this module wrote it. It is left alone and reported."""

    def __init__(self, path: Path) -> None:
        super().__init__()
        self.path = path


class _Writer:
    """Writes one day. ``whole`` turns false if a file could not be read, so that the day is tried again."""

    def __init__(self, day: date, config: Settings, report: Report) -> None:
        self.day, self.root, self.zone = day, config.root, config.zone
        self.report, self.whole = report, True
        self.folder = _folder(config.root, day)

    def read(self, path: Path) -> tuple[bytes | None, Doc | None]:
        data = _bytes(path)
        try:
            return data, None if data is None else parse(data, self.day, self.zone)
        except ValueError:
            raise _Unreadable(path) from None

    def put(self, path: Path, doc: Doc, listed: Sequence[dict[str, str]] = ()) -> int:
        """Merge with what is there and replace the file. Returns how many pieces only the text still has.

        T3 can correct a piece it still has. A piece that only the text has must be what the list says was written."""
        data, old = self.read(path)
        if old is not None and old.about.get("thread") != doc.about.get("thread"):
            raise _Unreadable(path)
        fresh = {e.key for e in doc.entries}
        have = {e.key: e.digest() for e in old.entries} if old else {}
        for entry in listed:
            if entry["key"] not in fresh and have.get(entry["key"]) != entry["digest"]:
                raise _Unreadable(path)
        kept = merge(old, doc)
        new = render(doc)
        if data == new:
            self.report.unchanged += 1
        else:
            ensure_private_dir(self.folder, base=self.root)
            atomic_write(path, new)
            self.report.written += 1
        return kept

    def thread(self, key: str, doc: Doc | None, path: Path | None) -> None:
        """One thread's text, then its list. The other order could list what was never written. ``doc`` is ``None`` if
        only the text still has this thread and day."""
        listed = _read_list(self.root, key)
        days = listed.setdefault("days", {})
        before = days.get(str(self.day), {})
        if doc is None:
            old = self.read(cast(Path, path))[1]
            if old is None:
                return
            doc = Doc(old.title, old.about)
            doc.left_out.update(before.get("left_out", {}))
            doc.rows = before.get("rows", 0)
        empty = not doc.entries and not doc.files and path is None
        if empty and not doc.rows:
            return
        if path is None and not empty:
            name = (
                f"{doc.entries[0].at:%H%M}" if doc.entries else "0000",
                _slug(doc.about["project"], 24),
                _slug(doc.title, 60),
                key,
            )
            path = self.folder / ("-".join(filter(None, name)) + ".md")
        current = len(doc.entries)
        gone = self.put(path, doc, before.get("entries", ())) if path else 0
        if doc.about.get("thread", "").startswith(_OUTSIDE):
            # A typed prompt and a session file each bring a part, so a part alone is no loss.
            gone = 0
        self.report.pieces += current
        if path and gone > before.get("gone", 0):
            self.report.kept.append(Kept(path, len(doc.entries), current))
        after = _listed(doc, path, before, gone)
        if after != before:
            days[str(self.day)] = after
            target = _list_path(self.root, key)
            ensure_private_dir(target.parent, base=self.root)
            whole = {"thread": doc.about.get("thread", ""), "days": days}
            # The run holds the one lock of the whole folder.
            atomic_write(target, json.dumps(whole, sort_keys=True).encode())

    def write(self, found: _Day) -> None:
        """A whole day of T3. A file whose thread T3 no longer has is checked against its list."""
        have = _existing(self.folder)
        self.add(found, have)
        for key in have.keys() - {key_of(tid) for tid in found.threads}:
            with self.reporting():
                self.thread(key, None, have[key])

    def add(self, found: _Day, have: dict[str, Path] | None = None) -> None:
        """These threads or sessions, and the owner's words in them, beside what the day has."""
        have = _existing(self.folder) if have is None else have
        for tid, doc in found.threads.items():
            key = key_of(tid)
            with self.reporting():
                self.thread(key, doc, have.get(key))
        if found.owner:
            about = {"day": f"{self.day} {self.zone.key}"}
            with self.reporting():
                doc = Doc("The owner's words", about, found.owner)
                self.put(self.folder / OWNER_FILE, doc)

    @contextmanager
    def reporting(self) -> Generator[None]:
        try:
            yield
        except _Unreadable as exc:
            self.report.unreadable.append(exc.path)
            self.whole = False


def _state(root: Path) -> dict[str, Any]:
    state = read_state(root / _STATE)
    if not isinstance(state, dict):
        raise HarnessError("history_state_invalid", paths=[root / _STATE])
    return cast(dict[str, Any], state)


def _update(root: Path, **values: JSON) -> None:
    def merge(old: JSON) -> JSON:
        return {**cast(dict[str, JSON], old), **values}

    update_state(root / _STATE, merge)


def _claim(config: Settings) -> dict[str, Any]:
    """The state of our folder. A folder that holds something else is refused before its permissions are touched."""
    root = config.root
    if root.is_dir() and not (root / _STATE).exists():
        if any(not path.name.startswith(".") for path in root.iterdir()):
            raise HarnessError("history_dir_not_empty", paths=[root])
    ensure_private_dir(root)
    state = _state(root)
    if state.get("zone", config.zone.key) != config.zone.key:
        raise HarnessError("history_zone_changed", paths=[root])
    if "zone" not in state:
        _update(root, zone=config.zone.key)
    return state


def _missing(config: Settings, before: date, forgotten: set[str]) -> set[date]:
    """The days before ``before`` of which T3 holds more rows than the lists account for."""
    end, zone = _instant(before, config.zone), config.zone
    held = Counter[str]()
    with _reading() as db:
        for tid, rows in db.execute(_HELD, (end,)):
            held[tid] += rows
        lists: dict[str, dict[str, Any]] = {}
        for tid, rows in held.items():
            key = key_of(tid)
            if key in forgotten:
                continue
            try:
                days = _days_in(config.root, key)
            except _Unreadable:
                # Reading the day again reports it.
                days = {}
            if rows > sum(d.get("rows", 0) for n, d in days.items() if n < str(before)):
                lists[tid] = days
        if not lists:
            return set()
        there = Counter[tuple[str, date]]()
        for tid, at in db.execute(_HELD_AT, (end, json.dumps(sorted(lists)))):
            there[tid, datetime.fromisoformat(at).astimezone(zone).date()] += 1
    return {
        day
        for (tid, day), rows in there.items()
        if rows > lists[tid].get(str(day), {}).get("rows", 0)
    }


class _Outside:
    """The sessions T3 did not run and the prompts typed in a terminal, each beside T3's threads of its day.

    `sources.json` holds one entry for every session file: its size and time when it was read, and what became of it.
    A file that is as it was is not opened again."""

    def __init__(
        self, config: Settings, report: Report, redact: Redactor, forgotten: set[str]
    ) -> None:
        self.config, self.report, self.redact = config, report, redact
        self.forgotten = forgotten
        self.known: defaultdict[str, dict[str, bool]] = defaultdict(dict)
        with _reading() as db:
            for native, tid, gone in db.execute(_KNOWN):
                if native:
                    self.known[native][tid] = bool(gone)

    def write(
        self, homes: Homes, stop: Callable[[], bool], unknown: Counter[str]
    ) -> None:
        account = self.config.root / _SOURCES
        seen = cast(dict[str, dict[str, Any]], read_state(account))
        prompts: defaultdict[str, list[Typed]] = defaultdict(list)
        fresh: set[str] = set()
        lists: dict[str, dict[str, Any]] = {}
        for path, (rows, size) in history_sessions.typed(homes).items():
            done = seen.get(str(path), {})
            # A list that is shorter than before was begun anew.
            start = done.get("lines", 0) if size >= done.get("size", 0) else 0
            lists[str(path)] = {"size": size, "lines": len(rows)}
            self.report.broken_rows += rows[start:].count(None)
            for row in filter(None, rows):
                prompts[row.id].append(row)
            fresh |= {row.id for row in filter(None, rows[start:])}
        files = list(history_sessions.files(homes))
        now: dict[str, dict[str, Any]] = {}
        for n, file in enumerate(files):
            name = str(file.path)
            mark = history_sessions.mark(file)
            if mark is None:
                continue
            done = seen.get(name)
            if done and file.id not in fresh and mark.items() <= done.items():
                now[name] = done
                self.report.sessions[done["is"]] += 1
                continue
            if stop():
                self.report.stopped, self.report.files_left = True, len(files) - n
                break
            start = done["size"] if done and done["is"] == _BY_T3 else 0
            try:
                session = history_sessions.read(file, start)
            except (
                OSError,
                ValueError,
                EOFError,
                LookupError,
                TypeError,
                zstd.ZstdError,
            ):
                self.report.sessions["unreadable"] += 1
                self.report.unreadable.append(file.path)
                continue
            if session is None:
                outcome = _BY_T3
            else:
                unknown.update(session.unknown)
                self.report.broken_rows += session.broken
                outcome = self.put(session, prompts.pop(file.id, []))
                fresh.discard(file.id)
            self.report.sessions[outcome or "unreadable"] += 1
            if outcome:
                now[name] = {**mark, "is": outcome}
            if n % 200 == 199:
                self.save(account, seen | now)
        if self.report.stopped:
            there = {str(file.path) for file in files} | lists.keys()
            now = {k: v for k, v in seen.items() if k in there} | now
            self.save(account, now)
            return
        for sid in sorted(fresh):
            row = prompts[sid][0]
            self.put(Session(sid, row.native), prompts[sid])
        self.save(account, now | lists)

    def save(self, account: Path, now: dict[str, dict[str, Any]]) -> None:
        atomic_write(account, json.dumps(now, sort_keys=True).encode())

    def said(self, tids: Iterable[str]) -> Counter[str]:
        """The digests of all pieces in the text of these threads."""
        return Counter(
            entry["digest"]
            for tid in tids
            for day in _days_in(self.config.root, key_of(tid)).values()
            for entry in day["entries"]
        )

    def put(self, session: Session, prompts: Sequence[Typed]) -> str | None:
        """Write one session. Returns what became of it, or ``None`` if a file of ours could not be read."""
        threads = self.known.get(session.native, {})
        if any(key_of(name) in self.forgotten for name in (session.id, *threads)):
            return "forgotten"
        if threads and all(threads.values()):
            return "deleted in T3"
        skipped = history_sessions.join(session, prompts)
        try:
            days, same = self.days(session, threads)
        except _Unreadable as exc:
            self.report.unreadable.append(exc.path)
            return None
        whole = True
        for day in sorted(days):
            writer = _Writer(day, self.config, self.report)
            writer.add(days[day])
            whole = whole and writer.whole
        typed = sum(e.kind == "prompt" for d in days.values() for e in d.owner)
        skipped["same as a message"] += same["prompt"]
        skipped["written"] += typed
        self.report.prompts.update(+skipped)
        if not whole:
            return None
        if any(doc.entries for d in days.values() for doc in d.threads.values()):
            return "written"
        return "in T3 word for word" if same else "nothing said"

    def days(
        self, session: Session, threads: Iterable[str]
    ) -> tuple[dict[date, _Day], Counter[str]]:
        """The session cut into the owner's days, without what T3's text or the session it was forked from has."""
        have = self.said(threads)
        source = session.forked_from
        above: set[tuple[str | None, str]] = {
            (entry.get("id"), entry["digest"])
            for day in (
                _days_in(self.config.root, key_of(source)) if source else {}
            ).values()
            for entry in day["entries"]
        }
        first = next((p.text for p in session.pieces if p.who != "Agent"), "")
        first = first.strip().partition("\n")[0]
        title = self.redact(line_of(session.title or first)[:200], count=False)[:80]
        meta = {
            "project": self.redact(project_of(session.folder), count=False),
            "thread": session.id,
            "parent": session.parent,
            "t3 thread": ", ".join(sorted(threads)),
            "agent": session.agent,
        }
        found: defaultdict[date, _Day] = defaultdict(_Day)
        same = Counter[str]()

        def doc_at(when: datetime) -> Doc:
            day = when.date()
            about = {**meta, "day": f"{day} {self.config.zone.key}"}
            empty = Doc(title or "untitled", {k: v for k, v in about.items() if v})
            return found[day].threads.setdefault(session.id, empty)

        def local(at: str) -> datetime:
            return datetime.fromisoformat(at).astimezone(self.config.zone)

        for piece in sorted(session.pieces, key=lambda p: p.at):
            when, origin = local(piece.at), f"{session.id}:{piece.origin}"
            entry = Entry(key_of(origin), when, piece.who, "")
            entry.text = self.redact(clean(piece.text))
            entry.kind, entry.origin = piece.kind, origin
            doc, digest = doc_at(when), entry.digest()
            if have[digest] > 0:
                have[digest] -= 1
                same[piece.kind] += 1
                doc.left_out["same as a message"] += 1
            elif (f"{source}:{piece.origin}", digest) in above:
                doc.left_out["copied from the session above"] += 1
            else:
                doc.entries.append(entry)
                if piece.who == "Owner":
                    about = {"in": f"{meta['project']} / {doc.title}"}
                    about["thread"] = session.id
                    owner = Entry(entry.key, when, "Owner", entry.text, about)
                    owner.kind = piece.kind
                    found[when.date()].owner.append(owner)
        for at, name in session.files:
            doc_at(local(at)).files.add(name)
        for (minute, why), n in session.left_out.items():
            doc_at(local(f"{minute}:00Z")).left_out[why] += n
        return found, same


def record(config: Settings) -> dict[str, Any]:
    """What the runs wrote down about themselves, or nothing before the first one."""
    return _state(config.root) if config.root.is_dir() else {}


def at_work(config: Settings) -> bool:
    """Whether a run holds the folder at this moment."""
    try:
        with exclusive_lock(config.root / ".lock", timeout_s=0):
            return False
    except HarnessError as exc:
        if exc.code not in ("state_lock_busy", "state_lock_reentrant"):
            raise
        return True


def write(
    *,
    now: datetime | None = None,
    since: date | None = None,
    homes: Homes | None = None,
    stop: Callable[[], bool] = lambda: False,
) -> Report:
    """Write the last seven days and today again, then every older day of which T3 holds more than the lists say, then
    the sessions in ``homes`` that T3 did not run. ``since`` reads all days from there again. ``stop`` is asked between
    two days and between two sessions. The next run does what is left."""
    config = settings()
    now = datetime.now(UTC) if now is None else now
    if since is not None and since > now.astimezone(config.zone).date():
        raise HarnessError("history_since_invalid")
    _claim(config)
    # A look at whether a run is at work holds the lock for an instant.
    with exclusive_lock(config.root / ".lock", timeout_s=2):
        stamp = now.astimezone(UTC).isoformat(timespec="seconds")
        _update(config.root, started=stamp)
        try:
            return _run(config, now, since, homes, stop)
        except Exception as exc:
            _failed(config.root, stamp, exc)
            raise


def _failed(root: Path, stamp: str, exc: Exception) -> None:
    """Keep the reason. If even that cannot be written, the start without an end tells of it."""
    code = exc.code if isinstance(exc, HarnessError) else type(exc).__name__
    with suppress(OSError, HarnessError):
        _update(root, failed={"at": stamp, "code": code})


def _run(
    config: Settings,
    now: datetime,
    since: date | None,
    homes: Homes | None,
    stop: Callable[[], bool],
) -> Report:
    redact, report, unknown = Redactor(), Report(), Counter[str]()
    today = now.astimezone(config.zone).date()
    state = _state(config.root)
    forgotten = set(cast(list[str], state.get("forgotten", [])))
    asked = [date.fromisoformat(state["next"])] if "next" in state else []
    asked += [since] if since is not None else []
    first = min([today - _LOOK_BACK, *asked])
    # From here on, days are read for the first time, or were left open.
    fresh = min([today - timedelta(1), *asked])
    missing = _missing(config, fresh, forgotten)
    recent = [first + timedelta(n) for n in range((today - first).days + 1)]
    days = [*recent, *sorted((d for d in missing if d < first), reverse=True)]
    open_days: list[date] = []
    for day in days:
        if stop():
            report.stopped = True
            break
        new = day >= fresh or day in missing
        found = _read_day(day, config, now, forgotten, redact, new=new)
        writer = _Writer(day, config, report)
        writer.write(found)
        report.days += 1
        report.unfinished += found.unfinished
        report.broken_rows += found.broken
        unknown |= found.unknown
        if day >= first and (not writer.whole or found.unfinished):
            open_days.append(day)
    report.days_left = len(days) - report.days
    if homes is not None and not report.stopped:
        _Outside(config, report, redact, forgotten).write(homes, stop, unknown)
    report.secrets, report.unknown = dict(redact.counts), dict(unknown)
    if not report.stopped:
        # The run's own word is no proof. Count once more what T3 holds of all days before yesterday.
        report.missing = len(_missing(config, today - timedelta(1), forgotten))
    _update(
        config.root,
        next=str(min([*open_days, *recent[report.days :], today])),
        last={
            "at": now.astimezone(UTC).isoformat(timespec="seconds"),
            "whole": report.whole,
            "stopped": report.stopped,
            "missing": report.missing,
            "days": report.days,
            "days_left": report.days_left,
            "files_left": report.files_left,
            "sessions": dict(report.sessions),
            "pieces": report.pieces,
            "kept": len(report.kept),
            "unreadable": len(report.unreadable),
            "broken_rows": report.broken_rows,
            "unknown": sum(report.unknown.values()),
            "unfinished": report.unfinished,
        },
    )
    if report.whole:
        _update(config.root, good=now.astimezone(UTC).isoformat(timespec="seconds"))
    return report


# --- forgetting ----------------------------------------------------------------------------------------------------

# The app copies a thread as a link: its scheme, the environment, then the thread.
_LINK: Final = re.compile("t3-thread:" + r"//v2/[^/]+/")


def forget(thread: str, *, apply: bool) -> list[Path]:
    """Remove a thread's text from every day and from the owner's files, and never write it again. What its session file
    added to T3's text goes with it. Without ``apply`` only name the files."""
    config = settings()
    thread = _LINK.sub("", thread.strip())
    if apply:
        _claim(config)
    elif not config.root.is_dir():
        return []
    with exclusive_lock(config.root / ".lock", timeout_s=2):
        threads = {thread} | _sessions_of(config, thread)
        keys = sorted(map(key_of, threads))
        found = [p for k in keys for p in config.root.glob(f"[0-9]*/*/*/*-{k}.md")]
        lists = [p for k in keys if (p := _list_path(config.root, k)).exists()]
        if not apply:
            return [*sorted(found), *lists]
        state = _state(config.root)
        known = set(cast(list[str], state.get("forgotten", [])))
        # First the note, then the files: a run that stops halfway can be repeated and brings nothing back.
        _update(config.root, forgotten=cast(JSON, sorted(known | set(keys))))
        for path in sorted({p.with_name(OWNER_FILE) for p in found}):
            _forget_owner(config, path, threads)
        for path in (gone := [*sorted(found), *lists]):
            if plan := fs.plan_removal(path, root=config.root):
                plan.apply()
        return gone


def _sessions_of(config: Settings, thread: str) -> set[str]:
    """The sessions whose text names ``thread`` as theirs."""
    found: set[str] = set()
    for path in _candidates(config.root, _days(config.root), thread.lower()):
        try:
            doc = _load(path, _day_of(config.root, path), config.zone)
        except ValueError:
            continue
        if doc and thread in doc.about.get("t3 thread", "").split(", "):
            found.add(doc.about["thread"])
    return found


def _forget_owner(config: Settings, path: Path, threads: set[str]) -> None:
    try:
        doc = _load(path, _day_of(config.root, path), config.zone)
    except ValueError:
        raise HarnessError("history_file_unreadable", paths=[path]) from None
    if doc is not None:
        rest = [e for e in doc.entries if e.about.get("thread") not in threads]
        if len(rest) != len(doc.entries):
            doc.entries = rest
            atomic_write(path, render(doc))


# --- finding -------------------------------------------------------------------------------------------------------


class Hit(NamedTuple):
    day: str
    clock: str
    who: str
    where: str
    thread: str
    text: str
    path: Path
    line: int


class Page(NamedTuple):
    hits: list[Hit]
    more: bool
    days: list[date]


def _day_of(root: Path, path: Path) -> date:
    year, month, day = path.relative_to(root).parts[:3]
    return date(int(year), int(month), int(day))


def _days(root: Path) -> list[date]:
    found: list[date] = []
    for path in root.glob("[0-9]*/[0-9]*/[0-9]*"):
        try:
            found.append(_day_of(root, path / "x"))
        except ValueError:
            continue
    return sorted(found)


def _flat(text: str) -> str:
    return " ".join(text.split()).lower()


def _candidates(root: Path, days: Iterable[date], word: str) -> Iterator[Path]:
    """Files that hold ``word`` in any case. ripgrep only makes this faster: both ways give the same files."""
    if rg := shutil.which("rg"):
        done = subprocess.run(
            [
                rg,
                "--no-config",
                "--no-ignore",
                "--text",
                "--ignore-case",
                "--fixed-strings",
            ]
            + ["--files-with-matches", "--glob", "*.md", "--", word, str(root)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=120,
        )
        if done.returncode in (0, 1):
            wanted = {str(_folder(root, day)) for day in days}
            for name in map(os.fsdecode, done.stdout.splitlines()):
                if os.path.dirname(name) in wanted:
                    yield Path(name)
            return
    for day in days:
        for path in sorted(_folder(root, day).glob("*.md")):
            if word in path.read_bytes().decode("utf-8", "replace").lower():
                yield path


def find(
    words: Sequence[str],
    *,
    owner: bool = False,
    since: date | None = None,
    project: str | None = None,
    limit: int = 20,
) -> Page:
    """Messages that hold every one of ``words``, newest first. A word may be a phrase; case and line breaks do not
    matter. A thread whose title matches is one hit. ``owner`` looks only in what the owner typed."""
    config = settings()
    terms = [term for term in map(_flat, words) if term]
    if not terms:
        raise HarnessError("history_words_missing")
    days = [d for d in _days(config.root) if since is None or d >= since]
    longest = max((token for term in terms for token in term.split()), key=len)
    by_day: defaultdict[date, list[Path]] = defaultdict(list)
    for path in _candidates(config.root, days, longest):
        if (path.name == OWNER_FILE) == owner:
            by_day[_day_of(config.root, path)].append(path)
    only = _flat(project or "")

    def matches(text: str) -> bool:
        flat = _flat(text)
        return all(term in flat for term in terms)

    hits: list[Hit] = []
    titles: set[str] = set()
    for day in sorted(by_day, reverse=True):
        found: list[Hit] = []
        for path in by_day[day]:
            try:
                doc = _load(path, day, config.zone)
            except ValueError:
                # A damaged file is still text: say where it is instead of leaving it out.
                found.append(Hit(str(day), "", "Damaged", "", "", "", path, 1))
                continue
            if doc is None:
                continue
            place = f"{doc.about.get('project', '')} / {doc.title}"
            thread = doc.about.get("thread", "")
            if not owner and only in _flat(place) and matches(doc.title):
                if thread not in titles and doc.entries:
                    titles.add(thread)
                    clock = f"{doc.entries[0].at:%H:%M}"
                    found.append(
                        Hit(str(day), clock, "Title", place, thread, doc.title, path, 1)
                    )
            for e in doc.entries:
                where = e.about.get("in", place)
                if only in _flat(where) and matches(e.text):
                    tid = e.about.get("thread", thread)
                    clock = f"{e.at:%H:%M:%S}"
                    found.append(
                        Hit(str(day), clock, e.who, where, tid, e.text, path, e.line)
                    )
        found.sort(key=lambda hit: hit.clock, reverse=True)
        hits += found
        if len(hits) > limit:
            return Page(hits[:limit], True, days)
    return Page(hits, False, days)


def status() -> dict[str, Any]:
    """Where the text is, which days it covers and what the last run said. ``missing_days`` is counted now: the days
    before the next run's start of which T3 holds more than the lists account for."""
    config = settings()
    days = _days(config.root)
    state = record(config)
    forgotten = set(cast(list[str], state.get("forgotten", [])))
    today = datetime.now(config.zone).date()
    before = date.fromisoformat(state["next"]) if "next" in state else today
    missing = _missing(config, before, forgotten)
    return {
        "dir": str(config.root),
        "time_zone": config.zone.key,
        "days": len(days),
        "first": str(days[0]) if days else None,
        "newest": str(days[-1]) if days else None,
        "missing_days": len(missing),
        "next": state.get("next"),
        "last": state.get("last"),
        "forgotten": len(state.get("forgotten", [])),
    }
