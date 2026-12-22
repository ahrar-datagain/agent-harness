"""What was said in T3, kept as plain text: one file per thread and day, and one per day with only the owner's words.

T3 keeps every message in one large database beside command output that is many times larger. `write` reads a day with a
fixed number of statements, removes secrets and writes `YYYY/MM/DD/<time>-<project>-<title>-<key>.md`. It takes the
messages, the questions put to the owner with their answers, approvals with their outcome, plans, and reports that exist
nowhere else. `history_rules` says what stays out. `find` searches the files.

Four rules hold for every run:

- A file belongs to a thread and a day. Its name is fixed when it is first written, so a new title changes the text and
  never makes a second file.
- A day never becomes shorter. What T3 no longer has stays in the text and is reported once (`Report.kept`).
- Beside the text, `lists/` holds one list per thread: the origin, kind and time of each piece, the digest of its text as
  written, how many pieces were left out and why, and the version of the rules. A later proof compares with that list.
- Nothing is skipped in silence. A run covers the last seven days again, because T3 also changes rows late. A message
  that is still open and a file that cannot be read hold the date from which the next run starts.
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
from collections.abc import Generator, Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Final, NamedTuple, cast
from zoneinfo import ZoneInfo

from harness_core import fs, history_rules, paths, t3_runs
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

__all__ = [
    "ATTACHMENT_ONLY",
    "CONTENT_NOTE",
    "OWNER_FILE",
    "Hit",
    "Kept",
    "Page",
    "Report",
    "Settings",
    "find",
    "forget",
    "settings",
    "source",
    "status",
    "write",
]

OWNER_FILE: Final = "_owner.md"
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
# T3 changes a row late: a reply that ran past midnight, a question answered days later, a repair after a restart.
_LOOK_BACK: Final = timedelta(days=7)
# T3 finishes a message within minutes. One that is still open after this was abandoned: write it as it is.
_OPEN_FOR: Final = timedelta(days=2)
_SUBAGENT_ANSWER: Final = "answered in a subagent thread; T3 does not record by whom"

_THREADS: Final = "orchestration_v2_projection_threads"
_MESSAGES: Final = "orchestration_v2_projection_messages"
_REQUESTS: Final = "orchestration_v2_projection_runtime_requests"
_ITEMS: Final = "orchestration_v2_projection_turn_items"
_SUBAGENTS: Final = "orchestration_v2_projection_subagents"
_PROJECTS: Final = "projection_projects"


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


def settings() -> Settings:
    """`history.toml` in the harness's configuration folder. `time_zone` is required, because it decides where a day
    ends and cannot change once text exists. `dir` is optional."""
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
    except OSError, TypeError, ValueError, KeyError, RuntimeError:
        raise HarnessError("history_config_invalid", paths=[file]) from None
    return Settings(root, zone)


# --- the file ------------------------------------------------------------------------------------------------------


@dataclass(slots=True)
class _Entry:
    key: str
    at: datetime
    who: str
    text: str
    about: dict[str, str] = field(default_factory=dict[str, str])
    line: int = 0
    kind: str = ""
    origin: str | None = None

    def digest(self) -> str:
        return hashlib.sha256(self.text.encode("utf-8", "replace")).hexdigest()

    def lines(self) -> int:
        return self.text.count("\n") + 1


@dataclass(slots=True)
class _Doc:
    title: str
    about: dict[str, str]
    entries: list[_Entry] = field(default_factory=list[_Entry])
    files: set[str] = field(default_factory=set[str])
    left_out: Counter[str] = field(default_factory=Counter[str])


_HEAD: Final = re.compile(r"## (\d\d:\d\d:\d\d) (\w+) \((\d+) lines?, ([0-9a-f]{12})\)")
_FILES: Final = re.compile(r"## Files changed \((\d+) lines?\)")


def _count(n: int) -> str:
    return f"{n} line" if n == 1 else f"{n} lines"


def _render(doc: _Doc) -> bytes:
    blocks = ["".join(f"{k}: {v}\n" for k, v in doc.about.items())]
    for e in doc.entries:
        about = "".join(f"{k}: {v}\n" for k, v in e.about.items())
        blocks.append(
            f"## {e.at:%H:%M:%S} {e.who} ({_count(e.lines())}, {e.key})\n{about}\n{e.text}\n"
        )
    if doc.files:
        names = sorted(doc.files)
        blocks.append(
            f"## Files changed ({_count(len(names))})\n\n" + "\n".join(names) + "\n"
        )
    return f"# {doc.title}\n{'\n'.join(blocks)}".encode("utf-8", "replace")


def _parse(data: bytes, day: date, zone: ZoneInfo) -> _Doc:
    """Read a file back. Every block states its number of lines, so text that looks like a heading is only text.
    ``ValueError`` if anything does not fit, which means the file was changed by something else."""
    lines = data.decode("utf-8").split("\n")

    def about(at: int) -> tuple[dict[str, str], int]:
        found: dict[str, str] = {}
        while lines[at]:
            key, _, value = lines[at].partition(": ")
            if not value:
                raise ValueError
            found[key] = value
            at += 1
        return found, at + 1

    try:
        if not lines[0].startswith("# "):
            raise ValueError
        meta, at = about(1)
        doc = _Doc(lines[0][2:], meta)
        while at < len(lines):
            head, files = _HEAD.fullmatch(lines[at]), _FILES.fullmatch(lines[at])
            if head is None and files is None:
                raise ValueError
            meta, at = about(at + 1)
            size = int(head[3] if head else cast(re.Match[str], files)[1])
            body = lines[at : at + size]
            if len(body) != size or lines[at + size] != "":
                raise ValueError
            if head:
                clock = datetime.combine(day, time.fromisoformat(head[1]), zone)
                doc.entries.append(
                    _Entry(head[4], clock, head[2], "\n".join(body), meta, at + 1)
                )
            else:
                doc.files.update(body)
            at += size + 1
    except IndexError:
        raise ValueError from None
    return doc


def _merge(old: _Doc | None, new: _Doc) -> int:
    """Add to ``new`` what only ``old`` has, and return how many messages those are."""
    if old is None:
        return 0
    have = {e.key for e in new.entries}
    kept = [e for e in old.entries if e.key not in have]
    # The text knows whole seconds. Within one, what is already written keeps its place, so nothing moves in later runs.
    place = {e.key: n for n, e in enumerate(old.entries)}
    new.entries = sorted(
        (*kept, *new.entries),
        key=lambda e: (int(e.at.timestamp()), place.get(e.key, len(place))),
    )
    new.files |= old.files
    return len(kept)


# --- reading T3 ----------------------------------------------------------------------------------------------------


@dataclass(slots=True)
class _Day:
    threads: dict[str, _Doc] = field(default_factory=dict[str, _Doc])
    owner: list[_Entry] = field(default_factory=list[_Entry])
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


def _key(name: str) -> str:
    return hashlib.sha256(name.encode("utf-8", "replace")).hexdigest()[:12]


def _clean(text: str) -> str:
    """T3 can hold half a character. A file cannot."""
    return text.encode("utf-8", "replace").decode("utf-8")


def _line(value: object, fallback: str = "") -> str:
    return " ".join(_clean(value if isinstance(value, str) else "").split()) or fallback


def _instant(day: date, zone: ZoneInfo) -> str:
    start = datetime.combine(day, time(), zone).astimezone(UTC)
    return start.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _items(raw: object) -> list[dict[str, object]]:
    found = cast(list[object], raw) if isinstance(raw, list) else []
    return [cast(dict[str, object], x) for x in found if isinstance(x, dict)]


def _words(value: object) -> str:
    """An answer as T3 stores it: a string, or a list for several choices."""
    parts = cast(list[object], value) if isinstance(value, list) else [value]
    return ", ".join(_clean(str(p)) for p in parts if p is not None)


def _question(raw: object) -> str:
    blocks: list[str] = []
    for q in _items(raw):
        head = ": ".join(
            filter(None, (_line(q.get("header")), _words(q.get("question"))))
        )
        options = [
            "- "
            + ": ".join(
                filter(None, (_line(o.get("label")), _line(o.get("description"))))
            )
            for o in _items(q.get("options"))
        ]
        blocks.append("\n".join((head, *options)))
    return "\n\n".join(blocks)


def _answer(raw: object, answers: dict[str, object]) -> str:
    asked = {str(q.get("id")): _words(q.get("question")) for q in _items(raw)}
    return "\n\n".join(
        f"{asked.get(key) or key}\n{_words(value)}" for key, value in answers.items()
    )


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

    def doc(self, tid: str) -> _Doc:
        if tid not in self.result.threads:
            title, project, raw = self.about[tid]
            parent, _, instance, model = (
                json.loads(cast(str, raw)) if raw else (None,) * 4
            )
            meta = {
                "project": self.redact(_line(project, "no project")),
                "thread": _line(tid),
                "parent": _line(parent),
                "agent": "/".join(filter(None, (_line(instance), _line(model)))),
                "day": f"{self.day} {self.zone.key}",
            }
            self.result.threads[tid] = _Doc(
                self.redact(_line(title, "untitled")),
                {k: v for k, v in meta.items() if v},
            )
        return self.result.threads[tid]

    def add(
        self, tid: str, origin: str, kind: str, at: str, who: str, text: str
    ) -> None:
        doc = self.doc(tid)
        when = datetime.fromisoformat(at).astimezone(self.zone)
        entry = _Entry(_key(origin), when, who, self.redact(_clean(text)))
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
            self.result.owner.append(_Entry(entry.key, when, who, entry.text, about))

    def messages(self, rows: list[tuple[Any, ...]], now: datetime) -> None:
        for tid, mid, role, streaming, created, payload in rows:
            if tid not in self.about:
                continue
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
            names = filter(None, (_line(a.get("name")) for a in _items(attached)))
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
            if reply is None or asked is None:
                self.result.broken += 1
                self.doc(tid).left_out["unreadable"] += 1
                continue
            answers, decision, feedback = json.loads(reply)
            questions, prompt, reason = json.loads(asked)
            choice = kind == "user_input"
            what = (
                _question(questions)
                if choice
                else "\n".join(
                    filter(None, (_line(kind), _words(prompt), _words(reason)))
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
                text, who = _answer(questions, answers), "Owner"
            elif decision or feedback:
                outcome = _OUTCOMES.get(str(decision), _words(decision) or "Answered")
                text = "\n".join(filter(None, (outcome, _words(feedback), "", what)))
                who = "Owner"
            else:
                text, who = f"Not answered: {_line(status)}\n{what}", "System"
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
            if payload is None:
                self.result.broken += 1
                self.doc(tid).left_out["unreadable"] += 1
                continue
            result, title = json.loads(payload)
            text = self.redact(_clean(result)) if isinstance(result, str) else ""
            if not text.strip():
                self.doc(tid).left_out["empty"] += 1
            elif hashlib.sha256(text.encode()).hexdigest() in said:
                self.doc(tid).left_out["same as a message"] += 1
            else:
                head = f"{_line(title)}\n" if title else ""
                self.add(tid, sid, "report", at, "Report", head + result)

    def items(self, rows: list[tuple[Any, ...]]) -> None:
        for tid, iid, kind, at, payload in rows:
            if payload is None:
                self.result.broken += 1
                self.doc(tid).left_out["unreadable"] += 1
                continue
            first, second, *more = json.loads(payload)
            if kind == "file_change":
                several = [_line(change.get("path")) for change in _items(second)]
                self.doc(tid).files.update(filter(None, several or [_line(first)]))
            elif kind == "proposed_plan":
                self.add(tid, iid, "plan", at, "Plan", _words(first))
            else:
                words = (
                    kind.replace("_", " "),
                    _words(first),
                    _words(second),
                    *map(_words, more),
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
    try:
        with source() as db:
            about = db.execute(_ABOUT).fetchall()
            said = db.execute(_SAID, reading.window).fetchall()
            asked = db.execute(_ASKED, reading.window).fetchall()
            active = json.dumps(sorted({row[0] for row in (*said, *asked)}))
            reported = db.execute(_REPORTED, reading.window).fetchall()
            if new:
                row = db.execute(_FIRST_ROW, (early,)).fetchone()[0] or 0
                carried = db.execute(
                    _CARRIED, (active, *reading.window, row)
                ).fetchall()
                unknown = db.execute(_UNKNOWN, (active,)).fetchall()
    except sqlite3.Error as exc:
        busy = getattr(exc, "sqlite_errorcode", 0) & 0xFF in (
            sqlite3.SQLITE_BUSY,
            sqlite3.SQLITE_LOCKED,
        )
        raise HarnessError(
            "history_source_busy" if busy else "history_source_failed",
            detail={"sqlite": getattr(exc, "sqlite_errorname", None) or "none"},
        ) from None
    reading.about = {t: tuple(rest) for t, *rest in about if _key(t) not in forgotten}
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


def _listed(
    doc: _Doc, path: Path, before: dict[str, Any], gone: int
) -> dict[str, JSON]:
    """The day's part of a thread's list. A piece that only the text still has keeps what the list knew about it."""
    known = {e["key"]: e for e in before.get("entries", ())}
    entries: list[JSON] = []
    for e in doc.entries:
        if e.origin is None:
            entries.append(known.get(e.key) or {"key": e.key, "digest": e.digest()})
        else:
            entries.append(
                {
                    "key": e.key,
                    "id": _clean(e.origin),
                    "kind": e.kind,
                    "who": e.who,
                    "at": e.at.astimezone(UTC).isoformat(timespec="milliseconds"),
                    "digest": e.digest(),
                }
            )
    return {
        "file": path.name,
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
    pieces: int = 0
    written: int = 0
    unchanged: int = 0
    unfinished: int = 0
    broken_rows: int = 0
    kept: list[Kept] = field(default_factory=list[Kept])
    unreadable: list[Path] = field(default_factory=list[Path])
    unknown: dict[str, int] = field(default_factory=dict[str, int])
    secrets: dict[str, int] = field(default_factory=dict[str, int])

    @property
    def ok(self) -> bool:
        return not (self.unreadable or self.broken_rows or self.unknown)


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


def _load(path: Path, day: date, zone: ZoneInfo) -> _Doc | None:
    data = _bytes(path)
    return None if data is None else _parse(data, day, zone)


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

    def read(self, path: Path) -> tuple[bytes | None, _Doc | None]:
        data = _bytes(path)
        try:
            return data, None if data is None else _parse(data, self.day, self.zone)
        except ValueError:
            raise _Unreadable(path) from None

    def put(self, path: Path, doc: _Doc, listed: Sequence[dict[str, str]] = ()) -> int:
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
        kept = _merge(old, doc)
        new = _render(doc)
        if data == new:
            self.report.unchanged += 1
        else:
            ensure_private_dir(self.folder, base=self.root)
            atomic_write(path, new)
            self.report.written += 1
        return kept

    def thread(self, key: str, doc: _Doc | None, path: Path | None) -> None:
        """One thread's text, then its list. The other order could list what was never written. ``doc`` is ``None`` if
        only the text still has this thread and day."""
        listed = _read_list(self.root, key)
        days = listed.setdefault("days", {})
        before = days.get(str(self.day), {})
        if doc is None:
            old = self.read(cast(Path, path))[1]
            if old is None:
                return
            doc = _Doc(old.title, old.about)
            doc.left_out.update(before.get("left_out", {}))
        elif not doc.entries and not doc.files and path is None:
            return
        if path is None:
            name = (
                f"{doc.entries[0].at:%H%M}" if doc.entries else "0000",
                _slug(doc.about["project"], 24),
                _slug(doc.title, 60),
                key,
            )
            path = self.folder / ("-".join(filter(None, name)) + ".md")
        current = len(doc.entries)
        gone = self.put(path, doc, before.get("entries", ()))
        self.report.pieces += current
        if gone > before.get("gone", 0):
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
        have = _existing(self.folder)
        work = [
            (k := _key(t), doc, have.pop(k, None)) for t, doc in found.threads.items()
        ]
        for key, doc, path in (
            *work,
            *((key, None, path) for key, path in have.items()),
        ):
            with self.reporting():
                self.thread(key, doc, path)
        if found.owner:
            about = {"day": f"{self.day} {self.zone.key}"}
            with self.reporting():
                doc = _Doc("The owner's words", about, found.owner)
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


def write(*, now: datetime | None = None, since: date | None = None) -> Report:
    """Write the last seven days and today again, and any older day that an earlier run left open. ``since`` only starts
    earlier than that, for the first run or a missing stretch."""
    config = settings()
    now = datetime.now(UTC) if now is None else now
    today = now.astimezone(config.zone).date()
    if since is not None and since > today:
        raise HarnessError("history_since_invalid")
    redact, report, unknown = Redactor(), Report(), Counter[str]()
    _claim(config)
    with exclusive_lock(config.root / ".lock", timeout_s=0):
        state = _state(config.root)
        forgotten = set(cast(list[str], state.get("forgotten", [])))
        starts = [today - _LOOK_BACK]
        starts += [date.fromisoformat(state["next"])] if "next" in state else []
        starts += [since] if since is not None else []
        first = min(starts)
        # From here on, days are read for the first time, or were left open.
        fresh = min([today - timedelta(1), *starts[1:]]) if "next" in state else first
        open_days: list[date] = []
        for n in range((today - first).days + 1):
            day = first + timedelta(n)
            found = _read_day(day, config, now, forgotten, redact, new=day >= fresh)
            writer = _Writer(day, config, report)
            writer.write(found)
            report.days += 1
            report.unfinished += found.unfinished
            report.broken_rows += found.broken
            unknown |= found.unknown
            if not writer.whole or found.unfinished:
                open_days.append(day)
        report.secrets, report.unknown = dict(redact.counts), dict(unknown)
        _update(
            config.root,
            next=str(min([*open_days, today])),
            last={
                "at": now.astimezone(UTC).isoformat(timespec="seconds"),
                "days": report.days,
                "pieces": report.pieces,
                "kept": len(report.kept),
                "unreadable": len(report.unreadable),
                "broken_rows": report.broken_rows,
                "unknown": sum(report.unknown.values()),
                "unfinished": report.unfinished,
            },
        )
    return report


# --- forgetting ----------------------------------------------------------------------------------------------------

# The app copies a thread as a link: its scheme, the environment, then the thread.
_LINK: Final = re.compile("t3-thread:" + r"//v2/[^/]+/")


def forget(thread: str, *, apply: bool) -> list[Path]:
    """Remove a thread's text from every day and from the owner's files, and never write it again. Without ``apply``
    only name the files."""
    config = settings()
    thread = _LINK.sub("", thread.strip())
    key = _key(thread)
    if apply:
        _claim(config)
    elif not config.root.is_dir():
        return []
    with exclusive_lock(config.root / ".lock", timeout_s=0):
        found = sorted(config.root.glob(f"[0-9]*/*/*/*-{key}.md"))
        listed = _list_path(config.root, key)
        if listed.exists():
            found.append(listed)
        if not apply:
            return found
        state = _state(config.root)
        known = set(cast(list[str], state.get("forgotten", [])))
        # First the note, then the files: a run that stops halfway can be repeated and brings nothing back.
        _update(config.root, forgotten=cast(JSON, sorted(known | {key})))
        for path in found:
            if path != listed:
                _forget_owner(config, path.with_name(OWNER_FILE), thread)
            if plan := fs.plan_removal(path, root=config.root):
                plan.apply()
        return found


def _forget_owner(config: Settings, path: Path, thread: str) -> None:
    try:
        doc = _load(path, _day_of(config.root, path), config.zone)
    except ValueError:
        raise HarnessError("history_file_unreadable", paths=[path]) from None
    if doc is not None:
        rest = [e for e in doc.entries if e.about.get("thread") != thread]
        if len(rest) != len(doc.entries):
            doc.entries = rest
            atomic_write(path, _render(doc))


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
    """Where the text is, which days it covers and what the last run said."""
    config = settings()
    days = _days(config.root)
    state = _state(config.root) if config.root.is_dir() else {}
    return {
        "dir": str(config.root),
        "time_zone": config.zone.key,
        "days": len(days),
        "first": str(days[0]) if days else None,
        "newest": str(days[-1]) if days else None,
        "next": state.get("next"),
        "last": state.get("last"),
        "forgotten": len(state.get("forgotten", [])),
    }
