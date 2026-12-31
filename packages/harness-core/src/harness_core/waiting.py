from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import sys
import time
from collections.abc import Callable, Collection, Generator, Mapping
from contextlib import contextmanager, suppress
from datetime import datetime
from pathlib import Path
from typing import Any, Final, Literal, NamedTuple, cast

from harness_core import (
    desk,
    files,
    migration_view,
    neighbours,
    said_once,
    t3_runs,
    threads,
    unsaid,
)
from harness_core.errors import HarnessError
from harness_core.neighbours import Row, since

EVENTS: Final = ("PostToolUse",)
ACP_EVENTS: Final = ("PostToolUse",)
STEP: Final = "AfterStep"
CODEX_EVENTS: Final = ("PostToolUse",)
SENDS: Final = ("t3_thread_send", "t3_thread_send_attachments")
CARD: Final = "request_secret"
CALLS: Final = "tool_call"
EVERY_S: Final = 20
AGAIN_S: Final = 600
OLD_S: Final = 900
KEPT_S: Final = 30 * 86_400
ROOM: Final = {"claude": 9000, "": 6000}
MOST: Final = 20

_RUNS: Final = "orchestration_v2_projection_runs"
_MESSAGES: Final = "orchestration_v2_projection_messages"
_THREADS: Final = "orchestration_v2_projection_threads"
_ITEMS: Final = "orchestration_v2_projection_turn_items"
_TASKS: Final = "orchestration_v2_projection_subagents"
_COLUMNS: Final[dict[str, Mapping[str, str]]] = {
    _RUNS: {
        **dict.fromkeys(("run_id", "thread_id", "status", "requested_at"), "TEXT"),
        **{"payload_json": "TEXT", "ordinal": "INTEGER"},
    },
    _MESSAGES: dict.fromkeys(("message_id", "payload_json"), "TEXT"),
    _THREADS: dict.fromkeys(("thread_id", "title", "payload_json"), "TEXT"),
}
_INDEXES: Final = {
    _RUNS + "_thread_status_idx": ("thread_id", "status"),
    _RUNS + "_recovery_idx": ("status", "thread_id"),
}
_OF_TASKS: Final[dict[str, Mapping[str, str]]] = {
    _RUNS: _COLUMNS[_RUNS],
    _MESSAGES: dict.fromkeys(("message_id", "thread_id", "run_id", "role", "updated_at", "payload_json"), "TEXT"),
    _TASKS: dict.fromkeys(("subagent_id", "thread_id", "child_thread_id", "status", "started_at", "completed_at", "payload_json"), "TEXT"),
}
_BY_TASK: Final = {_MESSAGES + "_latest_user_idx": ("thread_id", "updated_at", "message_id")}
_FUNCTIONS: Final = (
    *("json_extract", "json_valid", "json_array", "json_array_length", "json_type"),
    *("length", "substr", "instr"),
    *("count", "min", "max", "coalesce"),
)


def _json(row: str, name: str) -> str:
    return f"CASE WHEN json_valid({row}.payload_json) THEN json_extract({row}.payload_json, '$.{name}') END"


def _with(row: str) -> str:
    return f"{_json(row, 'modelSelection.instanceId')} || '/' || {_json(row, 'modelSelection.model')}"


KEEPS: Final = f"""coalesce({_json("m", "followsThreadSelection")}, 0) = 0
           AND coalesce({_json("m", "notification")}, {_json("m", "delegatedCompletion")}) IS NULL"""
_EDITED: Final = f"""CASE WHEN {_json("m", "updatedAt")} <> {_json("m", "createdAt")}
             AND coalesce({_json("m", "notification")}, {_json("m", "delegatedCompletion")}) IS NULL THEN {_json("m", "updatedAt")} END"""
_QUEUE: Final = f"""
    SELECT r.run_id, r.requested_at, m.message_id, json_array({_json("r", "queueHeld")}, {_json("r", "explicitQueue")},
           {_json("r", "steerWhenReadyRunId")}, {_json("m", "createdBy")}, {_json("m", "senderThreadId")},
           {_json("m", "linkedSender.environmentId")}, {_json("m", "linkedSender.threadId")},
           CASE WHEN {KEEPS} THEN {_with("r")} END, coalesce(json_valid(m.payload_json), 0) = 0,
           coalesce({_json("m", "notification")}, {_json("m", "delegatedCompletion")}) IS NOT NULL,
           {_json("r", "freshContext")}, {_json("r", "outputSchema")} IS NOT NULL, {_json("r", "delegatedTaskId")} IS NOT NULL,
           CASE WHEN {_json("m", "attachments")} IS NULL THEN 0 WHEN json_type(m.payload_json, '$.attachments') = 'array'
             THEN json_array_length(m.payload_json, '$.attachments') ELSE 1 END, substr({_json("m", "text")}, 1, 200),
           {_EDITED})
      FROM {_RUNS} r INDEXED BY {_RUNS}_thread_status_idx
      LEFT JOIN {_MESSAGES} m ON m.message_id = {_json("r", "userMessageId")}
     WHERE r.thread_id = ? AND r.status = 'queued' ORDER BY r.requested_at, r.ordinal
"""
_ACTIVE: Final = f"""
    SELECT r.run_id, {_with("r")}, (SELECT {_with("t")} FROM {_THREADS} t WHERE t.thread_id = r.thread_id)
      FROM {_RUNS} r INDEXED BY {_RUNS}_thread_status_idx
     WHERE r.thread_id = ? AND r.status IN ('preparing', 'starting', 'running', 'waiting') ORDER BY r.ordinal DESC LIMIT 1
"""
_TEXTS: Final = f"""
    SELECT m.message_id, {_json("m", "text")} FROM json_each(?) k CROSS JOIN {_MESSAGES} m ON m.message_id = k.value
"""
_TITLES: Final = f"""
    SELECT t.thread_id, t.title FROM json_each(?) k CROSS JOIN {_THREADS} t ON t.thread_id = k.value
"""
_ALL: Final = f"""
    SELECT r.thread_id, r.run_id, r.requested_at,
           coalesce({_json("r", "queueHeld")}, 0), NOT EXISTS (
             SELECT 1 FROM {_RUNS} a INDEXED BY {_RUNS}_thread_status_idx
              WHERE a.thread_id = r.thread_id AND a.status IN ('preparing', 'starting', 'running', 'waiting')),
           coalesce({KEEPS} AND {_with("r")} <> (SELECT {_with("t")} FROM {_THREADS} t WHERE t.thread_id = r.thread_id), 0)
      FROM {_RUNS} r INDEXED BY {_RUNS}_recovery_idx
      LEFT JOIN {_MESSAGES} m ON m.message_id = {_json("r", "userMessageId")}
     WHERE r.status IN ('queued', 'preparing', 'starting', 'running', 'waiting') AND r.status = 'queued'
"""
_WORKS: Final = f"""
    SELECT r.thread_id, {_json("r", "providerInstanceId")}, {_json("r", "startedAt")},
           (SELECT i.updated_at FROM {_ITEMS} i INDEXED BY {_ITEMS}_run_ordinal_idx
             WHERE i.run_id = r.run_id AND i.type IN ('command_execution', 'file_change') AND i.status = 'completed'
             ORDER BY i.ordinal DESC LIMIT 1)
      FROM {_RUNS} r INDEXED BY {_RUNS}_recovery_idx
     WHERE r.status IN ('queued', 'preparing', 'starting', 'running', 'waiting') AND r.status = 'running'
"""


_FRESH: Final = "it asks for a fresh session"
_DATA: Final = "whoever has sent it waits for a result as data"
_TASK: Final = "it is a task of its own, and whoever gave it waits for the result"
_ALONE: Final = (
    "nobody can read here what it is",
    "it is the result of something that this thread has started",
    *(_FRESH, _DATA, _TASK),
)
_COMMAND: Final = re.compile(r"/[\w:-]+(\s|$)")
_CHANGED: Final = f"""
    SELECT {_with("r")} <> (SELECT {_with("x")} FROM {_RUNS} x INDEXED BY {_RUNS}_thread_status_idx
            WHERE x.thread_id = r.thread_id AND x.status = 'failed' AND x.run_id <> r.run_id ORDER BY x.ordinal DESC LIMIT 1)
      FROM {_RUNS} r WHERE r.run_id = ?
"""


_DROP: Final = f"""
    SELECT r.thread_id, r.status, {_json("m", "createdBy")}, coalesce(s.thread_id, ''), coalesce(s.subagent_id, ''),
           (SELECT count(*) FROM {_RUNS} o INDEXED BY {_RUNS}_delegated_task_idx
             WHERE o.thread_id = r.thread_id AND json_valid(o.payload_json)
               AND json_extract(o.payload_json, '$.delegatedTaskId') = {_json("r", "delegatedTaskId")}),
           {_EDITED}, {_json("m", "text")}
      FROM {_RUNS} r LEFT JOIN {_MESSAGES} m ON m.message_id = {_json("r", "userMessageId")}
      LEFT JOIN {_TASKS} s ON s.subagent_id = {_json("r", "delegatedTaskId")} AND s.status NOT IN ('completed', 'failed', 'cancelled', 'interrupted')
     WHERE r.run_id = ?
"""
_CALLED: Final = f"""
    SELECT {_json("m", "delegatedCompletion.taskIds")} FROM {_MESSAGES} m INDEXED BY {_MESSAGES}_latest_user_idx
     WHERE m.thread_id = ? AND m.role = 'user' AND m.updated_at >= ? AND {_json("m", "delegatedCompletion")} IS NOT NULL
       AND instr({_json("m", "text")}, '[cancelled]')
"""
_NEVER: Final = f"""
    SELECT s.subagent_id, coalesce({_json("s", "remoteChild.environmentId")}, ''), coalesce(s.child_thread_id, {_json("s", "remoteChild.threadId")}),
           s.started_at, {_json("s", "title")}, coalesce(m.message_id, ''), coalesce(m.run_id <> r.run_id, 0),
           s.child_thread_id IS NULL OR coalesce({_json("m", "senderThreadId")} = s.thread_id, 0), s.completed_at,
           (SELECT l.status FROM {_RUNS} l INDEXED BY {_RUNS}_thread_ordinal_idx
             WHERE l.thread_id = s.child_thread_id AND {threads.began("l")} ORDER BY l.ordinal DESC LIMIT 1)
      FROM json_each(?) k CROSS JOIN {_TASKS} s ON s.subagent_id = k.value
      LEFT JOIN {_RUNS} r INDEXED BY {_RUNS}_delegated_task_idx ON r.thread_id = s.child_thread_id AND json_valid(r.payload_json)
            AND json_extract(r.payload_json, '$.delegatedTaskId') = s.subagent_id
      LEFT JOIN {_MESSAGES} m ON m.message_id = {_json("r", "userMessageId")}
     WHERE s.status = 'cancelled' AND {_json("s", "cancelledRunId")} IS NULL
       AND CASE WHEN s.child_thread_id IS NULL THEN {_json("s", "result")} = '(The thread in the linked environment ended without a reply.)'
             ELSE r.status = 'cancelled' AND {_json("r", "startedAt")} IS NULL END
"""


class One(NamedTuple):
    run: str
    at: float
    message: str
    held: bool
    later: bool
    ready: bool
    by: str
    sender: str
    machine: str
    there: str
    left: str
    alone: str
    with_: int
    first: str
    changed: float


class Closed(HarnessError):
    pass


@contextmanager
def _reader() -> Generator[Any]:
    try:
        with t3_runs.table_reader(_COLUMNS, _INDEXES, functions=_FUNCTIONS) as db:
            yield db
    except sqlite3.Error, HarnessError:
        raise Closed("t3_run_source_missing") from None


def titles(ids: Collection[str]) -> dict[str, str]:
    with _reader() as db:
        return dict(db.execute(_TITLES, (json.dumps([*ids]),)).fetchall())


def _seconds(text: object) -> float:
    with suppress(TypeError, ValueError):
        return datetime.fromisoformat(str(text)).timestamp()
    return 0.0


def _queue(db: Any, thread: str) -> tuple[list[One], str]:
    if not db.execute(f"SELECT 1 FROM {_RUNS} INDEXED BY {_RUNS}_thread_status_idx WHERE thread_id=? AND status='queued' LIMIT 1", (thread,)).fetchone():
        return [], ""
    active, *goes = db.execute(_ACTIVE, (thread,)).fetchone() or ("", None, None)
    found: list[One] = []
    for run, at, message, about in db.execute(_QUEUE, (thread,)).fetchall():
        held, later, ready, by, sender, machine, there, its, *alone, with_, first, changed = json.loads(about)
        found.append(
            One(
                *(run, _seconds(at), str(message or ""), bool(held), bool(later)),
                *(bool(ready), str(by or ""), str(sender or ""), str(machine or "")),
                str(there or ""),
                str(its) if its and None not in goes and its not in goes else "",
                next((why for why, so in zip(_ALONE, alone, strict=True) if so), ""),
                *(int(with_ or 0), str(first or "").lstrip(), _seconds(changed)),
            )
        )
    return found, active


def folder(state: Path) -> Path:
    return state / "waiting/threads"


def _file(state: Path, thread: str, kind: str) -> Path | None:
    if not re.fullmatch(r"[\w.:%@=+-]{1,200}", thread):
        return None
    return folder(state) / f"{thread}.{kind}"


def gate(root: Path) -> str:
    import shlex

    return (
        '[ "${T3CODE_THREAD_ID:-}" ] || exit 0\n'
        f'w={shlex.quote(str(root / "threads"))}/"$T3CODE_THREAD_ID"\n'
        '{ echo >|"$w.now"; } 2>/dev/null && [ "$w.now" -ot "$w.next" ] && exit 0\n'
    )


def _looked(state: Path, me: str) -> tuple[float, bool]:
    at = _file(state, me, "next")
    with suppress(OSError):
        if at:
            info = at.stat()
            return info.st_mtime - EVERY_S, bool(info.st_size)
    return 0.0, False


def unheard(state: Path) -> set[str]:
    of = dict.fromkeys(("run_id", "type", "status", "updated_at"), "TEXT")
    columns = {_RUNS: _COLUMNS[_RUNS], _ITEMS: {**of, "ordinal": "INTEGER"}}
    indexes = {_RUNS + "_recovery_idx": ("status", "thread_id"), _ITEMS + "_run_ordinal_idx": ("run_id", "ordinal")}
    with t3_runs.table_reader(columns, indexes, functions=_FUNCTIONS) as db:
        return {
            str(provider) for thread, provider, began, last in db.execute(_WORKS) if _seconds(last) - max(_looked(state, thread)[0], _seconds(began)) > OLD_S
        }


def _next(state: Path, me: str, when: float, always: bool) -> None:
    if at := _file(state, me, "next"):
        with open(at, "a") as file:
            if always and not file.tell():
                file.write("1")
        os.utime(at, (when, when))


@contextmanager
def _kept(state: Path, me: str) -> Generator[Row | None]:
    import fcntl

    at = _file(state, me, "json")
    if not at:
        yield None
        return
    if not at.parent.is_dir():
        files.ensure_private_dir(at.parent, base=state)
    with open(at.with_suffix(".lock"), "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield None
            return
        kept: Row = {}
        with suppress(OSError, ValueError):
            said: object = json.loads(at.read_bytes())
            kept = cast(Row, said) if isinstance(said, dict) else {}
        before = json.dumps(kept)
        yield kept
        if json.dumps(kept) != before:
            files.atomic_write(at, json.dumps(kept).encode(), durable=False)


def _tidy(state: Path, now: float) -> None:
    of: dict[str, list[tuple[float, str]]] = {}
    with os.scandir(folder(state)) as inside:
        for one in inside:
            with suppress(FileNotFoundError):
                its_ = one.stat().st_mtime, one.path
                of.setdefault(one.name.rpartition(".")[0], []).append(its_)
    for path in (at for its in of.values() if now - max(its)[0] > KEPT_S for _, at in its):
        Path(path).unlink(missing_ok=True)


def _others(me: str, before: float) -> tuple[bool, set[str]]:
    from harness_core import host, paths

    places: list[Path] = []
    with suppress(HarnessError):
        config = paths.resolve()
        part: object = host.settings(config).get("waiting", {})
        found = cast(Row, part).get("others") if isinstance(part, dict) else None
        named = cast(list[object], found) if isinstance(found, list) else []
        places = [host.place(config, str(name)) for name in named]
    alive, shown = False, set[str]()
    file = re.sub(r"[^A-Za-z0-9._-]", "_", me) + ".json"
    for place in places:
        try:
            said = json.loads((place / file).read_bytes())
            last, its = float(said["last_read"]), said.get("shown")
        except FileNotFoundError:
            alive |= not before
            continue
        except OSError, ValueError, TypeError, KeyError:
            continue
        alive |= not before or last >= before - EVERY_S - 10
        if isinstance(its, dict | list):
            shown |= {str(run) for run in cast(Collection[object], its)}
    return alive, shown


def _call(action: str, **more: str) -> str:
    said = "".join(f', {name}="{value}"' for name, value in more.items() if value)
    return f'`t3_queue(action="{action}"{said})`'


def _who(one: One, titles: Mapping[str, str], names: Mapping[str, str]) -> str:
    if one.by == "user":
        return "your user, typed in T3"
    if one.there:
        on = names.get(one.machine) or one.machine
        return f"an agent, not your user: thread {one.there} on {on}"
    if one.sender:
        title = threads.one_line(titles.get(one.sender, ""), 90)
        return f'an agent, not your user: thread {one.sender} "{title}"'
    return "T3 or a tool, not your user"


def _whose(left: str) -> str:
    from harness_core.goes_on import NAMES

    instance, _, model = left.partition("/")
    return threads.one_line(f"{NAMES.get(instance, instance)} ({model})", 90)


def _now(one: One) -> bool:
    if one.alone != _TASK or one.by != "agent" or one.with_:
        return False
    from harness_core import readings

    return bool(one.there or one.sender) and not readings.marked(one.first)


def _ways(one: One, active: str) -> str:
    if one.alone and not _now(one):
        return f"Leave this one in the queue. T3 gives it a turn of its own after this one, because {one.alone}."
    maybe = ""
    if _COMMAND.match(one.first) and not one.with_:
        maybe = "If this is a command, leave it: T3 carries it out itself after this turn. If it is none: "
    if one.alone:
        to = (one.machine, one.there) if one.there else (threads.machine(), one.sender)
        return (
            f"{maybe}If it is a new piece of work, leave it: T3 gives it a turn of its own after this one. If it is short or about what "
            f"you are doing, do it now. If it asks for something, tell its sender in one line what came of it, or nobody hears of it: "
            f"{neighbours.send(*to, '')}. Only then drop it: `harness radar drop {one.run}`."
        )
    drop = f"If it is of no use any more: {_call('cancel', queuedRunId=one.run)}, and it is gone from this thread."
    if one.by == "user":
        drop = "Don't drop it: your user would no longer find it in this thread."
    if one.with_:
        many = "an attachment" if one.with_ == 1 else f"{one.with_} attachments"
        drop = f"Don't drop it: it has {many}, and only T3 can give you {'that' if one.with_ == 1 else 'those'}."
    if active and one.left:
        whose, stays = _whose(one.left), one.by == "user" or one.with_
        then = f"and leave it there. {drop}" if stays else f"and drop it only once that is done: {_call('cancel', queuedRunId=one.run)}."
        return f"{maybe}Don't take it into this turn: it came when you worked with {whose}, and T3 would take you back to that. Do what it says, {then}"
    if not active:
        return maybe + drop
    take = _call("promote_to_steer", queuedRunId=one.run, targetRunId=active)
    return f"{maybe}Take it into this turn: {take}. {drop}"


def _seen(note: list[float] | None) -> float:
    return note[0] if note and len(note) > 2 else 0


def _unread(one: One, shown: Mapping[str, list[float]]) -> bool:
    return one.run not in shown or one.changed > _seen(shown[one.run])


def _names(state: Path) -> Mapping[str, str]:
    with suppress(*neighbours.broken()), neighbours.opened(state) as db:
        if db:
            return dict(db.execute("SELECT id, name FROM machines").fetchall())
    return {}


def _show(
    db: Any,
    queue: list[One],
    active: str,
    shown: dict[str, list[float]],
    room: int,
    now: float,
    state: Path,
) -> tuple[list[str], bool]:
    new = [one for one in queue if _unread(one, shown)]
    out: list[str] = []
    if first := new[:MOST]:
        texts = dict(db.execute(_TEXTS, (json.dumps([one.message for one in first]),)).fetchall())
        senders = sorted({one.sender for one in first if one.sender})
        titles = dict(db.execute(_TITLES, (json.dumps(senders),)).fetchall())
        known: Mapping[str, str] = _names(state) if any(one.there for one in first) else {}
        for one in first:
            text = said_once.foreign(str(texts.get(one.message) or "")) or "(without a text)"
            later = ", sent for a later turn on purpose" if one.later else ""
            later += ", and changed since you read it" if one.run in shown else ""
            head = f"From {_who(one, titles, known)}, {since(now - one.at)} ago{later}:"
            tail = f"-> {_ways(one, active)}"
            around = len(HEAD) + len(TAIL) + len(head) + len(tail) + 250
            left = room - sum(map(len, out)) - around
            if len(text) > left:
                if out:
                    break
                more = _call("read", queuedRunId=one.run)
                text = f"{text[:left]}… [{len(text)} letters in all, the rest: {more}]"
            out.append(f"{head}\n{text}\n{tail}")
            shown[one.run] = [now, now, 1]
    return out, len(new) > len(out)


def _again(queue: list[One], active: str, shown: dict[str, list[float]], now: float) -> list[str]:
    still = [one for one in queue if one.run in shown and (not one.alone or _now(one))]
    if not still or now - max(shown[one.run][1] for one in still) < AGAIN_S:
        return []
    for one in still:
        shown[one.run][1] = now
    many = "1 message" if len(still) == 1 else f"{len(still)} messages"
    begins = threads.one_line(still[0].first, 60)
    line = (
        f"{many} that you have read still wait{'s' if len(still) == 1 else ''} in T3's queue, the oldest for "
        f"{since(now - still[0].at)}{f': "{begins}"' if begins else ''}. {_ways(still[0], active)} All of them: {_call('list')}."
    )
    return [said_once.once(line)]


_WORKS_ON: Final = frozenset(("preparing", "starting", "running"))
_CALLED_S: Final = 3600


def _called(db: Any, me: str, since_: float) -> set[str]:
    at = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(since_))
    return {str(id_) for (ids,) in db.execute(_CALLED, (me, at)) for id_ in json.loads(ids)}


def _just_called(me: str, before: float) -> bool:
    with suppress(ValueError, sqlite3.Error, HarnessError), t3_runs.table_reader(_OF_TASKS, _BY_TASK, functions=_FUNCTIONS) as db:
        return bool(_called(db, me, before))
    return False


def _works_on(state: Path, me: str, kept: Row, before: float, now: float, room: int) -> list[str]:
    told, open_ = ({id_: when for id_, when in kept.get(part, {}).items() if now - when < 2 * _CALLED_S} for part in ("works", "open"))
    with t3_runs.table_reader(_OF_TASKS, {**_BY_TASK, _RUNS + "_thread_ordinal_idx": ("thread_id", "ordinal")}, functions=_FUNCTIONS) as db:
        new = (_called(db, me, max(before - 60, now - _CALLED_S)) | open_.keys()) - told.keys()
        rows = db.execute(_NEVER, (json.dumps(sorted(new)),)).fetchall() if new else []
    here, its = threads.machine(), dict[tuple[str, ...], list[tuple[float, str, str]]]()
    world = desk.glimpse(state, here) if any(row[1] for row in rows) else None
    later: set[str] = set()
    for id_, machine, thread, sent, title, message, taken, mine, ended, is_ in rows:
        if machine:
            if not world or world.listed.get(machine, 0) < _seconds(ended):
                later.add(id_)
                continue
            is_ = desk.state_of(world, (machine, thread))
        goes = "works on" if is_ in _WORKS_ON else "was not stopped" if is_ in ("waiting", "completed") else ""
        how = "taken" if taken else "read" if not machine and message in _kept_of(state, thread, "read") else ""
        if goes:
            its.setdefault((machine, thread, goes, how, "your" if mine else "the"), []).append((_seconds(sent), str(title or thread), id_))
    out: list[str] = []
    for (_, _, goes, how, whose), sent_ in its.items():
        one, at = len(sent_) == 1, [*dict.fromkeys(desk.clock(at) for at, _, _ in sorted(sent_))]
        when = " and ".join(at) if len(at) < 3 else f"{at[0]} to {at[-1]}"
        what = f"{whose} {'message' if one else f'{len(sent_)} messages'} of {when}"
        did = {
            "taken": f"It has taken {what} into its turn",
            "read": f"It has read {what} and taken {'it' if one else 'them'} out of its queue",
            "": f"Only {what} {'has' if one else 'have'} left its queue",
        }[how]
        line = f'"{threads.one_line(sent_[0][1], 90)}" {goes}. {did}, and T3 calls that "cancelled".'
        if out and sum(map(len, [*out, line])) > room:
            later |= {id_ for *_, id_ in sent_}
        else:
            out.append(line)
    kept["works"] = told | dict.fromkeys(new - later, now)
    kept["open"] = {id_: when for id_ in later if now - (when := open_.get(id_, now)) < _CALLED_S}
    return out


def _anew(state: Path, me: str, run: str) -> str:
    now, shown = time.time(), dict[str, list[float]]()
    with _kept(state, me) as kept, _reader() as db:
        queue, active = _queue(db, me)
        out, _ = _show(db, [one for one in queue if one.run == run], active, shown, ROOM[""], now, state)
        if kept is not None:
            kept["shown"] = {**kept.get("shown", {}), **shown}
    return "\n".join(out)


def drop(run: str) -> tuple[bool, str]:
    from harness_core import move_t3, paths

    if not (me := os.environ.get("T3CODE_THREAD_ID", "")):
        return False, "Only the thread for which a message waits can drop it, and nothing here says which thread this is."
    columns = {**_OF_TASKS, _MESSAGES: _COLUMNS[_MESSAGES]}
    state = paths.resolve().state
    seen = _seen(_kept_of(state, me, "shown").get(run))

    def stands() -> tuple[str, str, str, str, str, int, bool, str] | None:
        with t3_runs.table_reader(columns, {}, functions=_FUNCTIONS) as db:
            if not (row := db.execute(_DROP, (run,)).fetchone()):
                return None
            *its, changed, text = row
            return (*its, _seconds(changed) > seen, str(text or ""))

    def may(what: Literal["go", "hush"]) -> bool:
        return bool(row := stands()) and row[1] == ("queued" if what == "go" else "cancelled") and not row[6] and (what == "go" or row[5] == 1)

    no = f"T3 can't be asked for that right now. Drop it with {_call('cancel', queuedRunId=run)}."
    try:
        if not (row := stands()):
            return False, "T3 knows no such message."
        thread, status, by, parent, task, *_ = row
        if thread != me:
            return False, "That message waits for another thread, so it stays there."
        if by == "user":
            return False, "Your user typed it, so it stays in the queue."
        if status == "queued":
            with suppress(HarnessError, move_t3.Changed, move_t3.Refused, move_t3.Lost):
                move_t3.drop(thread, run, parent, task, may)
            row = stands() or row
        if row[1] == "queued" and row[6]:
            return False, f"Its sender has changed it, so it stays. This is how it stands now:\n\n{_anew(state, me, run)}"
    except sqlite3.Error, HarnessError:
        return False, no
    _, status, *_, changed, text = row
    if status == "cancelled":
        if changed:
            return (
                False,
                f"It is out of the queue, but its sender had just changed it, and nobody else brings you that. If a file belongs to it, ask them for it. It says now:\n{said_once.foreign(text)}",
            )
        return True, "It is out of the queue."
    if status != "queued":
        return False, "It has a turn of its own already. Do there what it asks for."
    return False, no


HEAD: Final = "Messages wait for you in T3's queue. T3 itself would bring only one of them, after this turn."
TAIL: Final = (
    "Each that you don't drop comes once more as a message of its own, soon if you take it in, else after this turn. It is the same one: don't do"
    " it twice. What you take in has left the queue. A command that runs when it comes may be moved to the background, where it"
    " goes on."
)


def _readings(state: Path, me: str, now: float, begins: bool, room: int) -> str:
    from harness_core import readings

    return readings.between(state, me, now, begins, room)


def _handed(state: Path, me: str, now: float, begins: bool, room: int) -> str:
    from harness_core import handed

    return handed.between(state, me, now, room)


def _not_sent(state: Path, me: str, now: float, begins: bool, room: int) -> str:
    from harness_core import kept_messages

    return kept_messages.between(state, me, now, begins, room)


def _words(state: Path, me: str, now: float, begins: bool, room: int) -> str:
    from harness_core import words

    return words.beside(state, me, now, begins, room)


def _shared_memory(state: Path, me: str, now: float, begins: bool, room: int) -> str:
    from harness_core import disk_shm

    return disk_shm.notice(state, me, now, begins, room)


BESIDE: Final[Mapping[str, Callable[[Path, str, float, bool, int], str]]] = {
    "words": _words,
    "not sent": _not_sent,
    "handed out": _handed,
    "readings": _readings,
    "desk": desk.between,
    "builds on": desk.builds_on,
    "shared memory": _shared_memory,
}
AFTER_S: Final = 4


def _look(
    state: Path,
    me: str,
    room: int,
    now: float,
    always: bool,
    first: bool,
    told: list[str],
    later: list[Callable[[], str]] | None = None,
    cut: Callable[[str], object] = str,
    timed_cut: Callable[[str, Row], object] | None = None,
) -> str:
    began = time.monotonic()
    before, _ = _looked(state, me)
    if not first and 0 <= now - before < EVERY_S and not _just_called(me, before):
        return ""
    with _kept(state, me) as kept:
        if kept is None:
            return ""
        if not before:
            _tidy(state, now)
        _next(state, me, now + EVERY_S, always)
        said: list[str] = kept.pop("notes", [])
        out: list[str] = []
        with unsaid.noted("works on"):
            said += _works_on(state, me, kept, before, now, room // 3)
        with suppress(Closed), _reader() as db:
            queue, active = _queue(db, me)
            queue = [one for one in queue if not one.ready]
            waits = {one.run for one in queue}
            shown: dict[str, list[float]] = {run: at for run, at in kept.get("shown", {}).items() if run in waits}
            alive, theirs = _others(me, before) if queue else (False, set[str]())
            shown |= {run: [0.0, now] for run in theirs & waits - shown.keys()}
            if queue and not alive:
                out, more = _show(db, queue, active, shown, room - sum(len(text) + 2 for text in said), now, state)
                if more:
                    _next(state, me, now, always)
                    left = sum(_unread(one, shown) for one in queue)
                    out.append(f"{left} more come{'s' if left == 1 else ''} at your next step.")
                around = said_once.once(HEAD), said_once.once(TAIL)
                out = [around[0], *out, around[1]] if out else _again(queue, active, shown, now)
            if queue and now - queue[0].at > OLD_S / 2:
                with suppress(OSError, HarnessError):
                    if neighbours.wants(state, str(Path.home()), now):
                        neighbours.begin()
            if shown or "shown" in kept:
                kept["shown"] = shown
            if shown or kept.get("read"):
                read: Row = kept.setdefault("read", {})
                for one in queue:
                    if one.run in shown and (who := one.there or one.sender):
                        read[one.message] = now, desk.key(one.run, who), who, one.at
                with suppress(*neighbours.broken()):
                    marks = desk.withdrawals(state, threads.machine(), {v[1] for v in read.values()})
                    if ids := [m for m, v in read.items() if v[1] in marks]:
                        left = room - sum(len(t) + 2 for t in said + out)
                        for m, text in db.execute(_TEXTS, (json.dumps(ids[:MOST]),)):
                            _, _, who, at = read[m]
                            line = f"The message from {who} on {datetime.fromtimestamp(at).astimezone():%d %b %H:%M %Z} (“{threads.one_line(text, 60)}”) was taken back, don't act on it."
                            left -= len(line) + 2
                            if left >= 0:
                                said.append(line)
                                del read[m]
                kept["read"] = {k: v for k, v in read.items() if now - v[0] < KEPT_S}
        left = room - sum(len(text) + 2 for text in [*said, *out])

        def notices(kept: Row, start: float, allowance: float) -> str:
            ends = start + allowance
            missed, considered = [one for one in kept.pop("missed", []) if one in BESIDE], "messages"
            order = [*missed, *(one for one in BESIDE if one not in missed)]
            attempted, reason = "", "before"
            parts: dict[str, float] = {}
            try:
                while order and time.monotonic() < ends:
                    considered = order[0]
                    with unsaid.noted(considered):
                        space = left - sum(len(text) + 2 for text in told)
                        if space > 0:
                            since = time.monotonic() if timed_cut else 0
                            attempted, reason = considered, "failed"
                            try:
                                text = BESIDE[considered](state, me, now, first, space)
                            except migration_view.Late:
                                reason = "interrupted"
                                raise
                            finally:
                                if timed_cut:
                                    parts[attempted] = (time.monotonic() - since) * 1000
                            reason = "completed"
                            if text:
                                told.append(text)
                        else:
                            reason = "skipped"
                    del order[0]
            except migration_view.Late:
                if reason != "interrupted":
                    reason = "between"
                order = [*order[1:], *order[:1]]
            if order:
                kept["missed"] = order
                if timed_cut:
                    timed_cut(considered, {"reason": reason, "last": attempted, "ms": (time.monotonic() - start) * 1000, "parts": parts})
                else:
                    cut(considered)
            return "\n\n".join(told)

        if later is None:
            notices(kept, began, migration_view.LIMIT_S / 2)
        else:

            def after() -> str:
                with _kept(state, me) as locked:
                    return "" if locked is None else notices(locked, time.monotonic(), AFTER_S / 2)

            later.append(lambda: _in_time(after, AFTER_S))
    return "\n\n".join([*said, *out])


def _in_time(ask: Callable[[], str], limit_s: float = migration_view.LIMIT_S) -> str:

    def quiet() -> str:
        try:
            return ask()
        except Closed:
            return ""

    return migration_view.in_time(quiet, "Waiting messages", limit_s)


def _helper(payload: Mapping[str, Any]) -> bool:
    root = payload.get("rootConversationId")
    return bool(payload.get("agent_id") or (root and root != payload.get("conversationId")))


def at_event(
    event: str,
    payload: Mapping[str, Any],
    state: Path,
    later: list[Callable[[], str]] | None = None,
    cut: Callable[[str], object] = str,
    timed_cut: Callable[[str, Row], object] | None = None,
) -> str:
    me = os.environ.get("T3CODE_THREAD_ID", "")
    if not me or _helper(payload) or not neighbours.switched_on():
        return ""
    always = event in ("PostToolBatch", "PreInvocation", STEP)
    begins = event == "UserPromptSubmit" or payload.get("invocationNum") == 0
    room = ROOM["claude" if event == "PostToolBatch" else ""]

    def said() -> str:
        mine, told = "", list[str]()
        began = time.monotonic() if timed_cut else 0
        try:
            with unsaid.noted("messages"):
                if begins:
                    from harness_core import goes_on

                    with suppress(*goes_on.ODD):
                        if hint := goes_on.first_reply(me):
                            told.append(hint)
                mine = _look(state, me, room, time.time(), always, begins, told, later, cut, timed_cut)
                _sets(payload, state, me, event)
        except migration_view.Late:
            if timed_cut:
                timed_cut("messages", {"reason": "messages", "last": "", "ms": (time.monotonic() - began) * 1000, "parts": {}})
            else:
                cut("messages")
            if not mine and not told:
                raise
        return "\n\n".join(filter(None, [mine, *told]))

    return _in_time(said)


def _calls(payload: Mapping[str, Any]) -> list[Row]:
    rows = payload.get("tool_calls")
    if not isinstance(rows, list):
        return [cast(Row, payload)]
    return [cast(Row, c) for c in cast(list[object], rows) if isinstance(c, dict)]


def _sets(payload: Mapping[str, Any], state: Path, me: str, event: str) -> None:
    now, to, taken = time.time(), list[str](), dict[str, Row]()
    for call in _calls(payload):
        name, args = asked(call)
        if not (who := args.get("threadId")):
            continue
        if name.endswith("t3_thread_configure") and args.get("modelSelection"):
            to.append(who)
        if event in (STEP, "PostToolBatch") and name.endswith("t3_queue") and who != me:
            result = [call.get("tool_response"), call.get("result")]
            if args.get("action") == "cancel" and _answer(result, has=frozenset({"sequence"})):
                taken[desk.key(args["queuedRunId"], me)] = args
    if taken:
        desk.note(state, taken, now, desk.HOOK_S)
        here = threads.machine()
        for who in {a["threadId"] if a.get("environmentId") in (None, here) else "" for a in taken.values()}:
            if not who:
                desk.spread(state, now)
            elif folder(state).is_dir():
                _next(state, who, now, False)
    if not to:
        return
    with _kept(state, me) as kept:
        if kept is not None:
            before: dict[str, float] = kept.get("set", {})
            kept["set"] = {id_: at for id_, at in before.items() if now - at < OLD_S} | dict.fromkeys(to, now)


_SENT: Final = frozenset({"delivery", "threadId"})


def _answer(said: object, deep: int = 0, has: frozenset[str] = _SENT) -> Row:
    if isinstance(said, dict):
        row = cast(Row, said)
        if has <= row.keys():
            return row
        said = [*row.values()]
    if isinstance(said, str) and said.lstrip()[:1] in ("{", "["):
        with suppress(ValueError, RecursionError):
            return _answer(json.loads(said), deep + 1, has) if deep < 5 else {}
    if isinstance(said, list) and deep < 5:
        for one in cast(list[object], said):
            if found := _answer(one, deep + 1, has):
                return found
    return {}


def given(said: object) -> Row:
    if isinstance(said, str):
        with suppress(ValueError, RecursionError):
            said = json.loads(said)
    return cast(Row, said) if isinstance(said, dict) else {}


def asked(payload: Mapping[str, Any]) -> tuple[str, Row]:
    call = given(payload.get("toolCall"))
    name = str(payload.get("tool_name") or call.get("name") or "")
    args = given(payload.get("tool_input") or call.get("args"))
    if name.endswith(CALLS):
        return str(args.get("name") or ""), given(args.get("arguments"))
    return name, args


_NOTHING: Final = "Nothing to do."


def _apart(args: Row, got: Row) -> str:
    if args.get("freshContext"):
        return _FRESH
    if args.get("outputSchema") is not None:
        return _DATA
    return _TASK if got.get("taskId") else ""


_HAND_IN: Final = re.compile(r"\b(?:hand(?:ed)?[ -]in|ready|done|finished|completed)\b", re.I)
_COMMIT: Final = re.compile(r"\b[0-9a-f]{7,40}\b", re.I)
_URGENT: Final = re.compile(
    r"[?？]|\b(?:stuck|blocked|failed|failure|error|wrong|stop|hold|don['’]t|do not|must not|cannot|"
    r"can['’]t|need (?:you|your|help)|please|question|decision|not (?:ready|done(?!:)|finished)|harness desk)\b",
    re.I,
)


def _report(state: Path, me: str, to: threads.Address, text: str, now: float) -> str:
    if _URGENT.search(text) or not (_COMMIT.search(text) or _HAND_IN.search(text)):
        return ""
    from harness_core import screen, who_hears

    day = datetime.fromtimestamp(now).date().isoformat()
    with _kept(state, me) as kept:
        if kept is None or kept.get("desk_day") == day:
            return ""
        here = threads.machine()
        world = desk.glimpse(state, here)
        mine = here, me
        lead = who_hears.leads(world, mine)
        if not lead and who_hears.not_known(world, mine):
            lead = desk.lead_of(state, world, mine)[1]
        if not lead or world.now(lead) != threads.follow(world.moves, to):
            return ""
        words = threads.one_line(text, desk.LETTERS + 1)
        call = screen.command("harness desk say {}", words) if len(words) <= desk.LETTERS else ""
        call = call or 'harness desk say "What changed in one line"'
        if _HAND_IN.search(text):
            call += ' --ready --asked "..." --seen "..." --not-done "..." --different "..." --people "..."'
        kept["desk_day"] = day
    return f"Next time put this update on your lead's desk with `{call}`. No second message is needed."


def _theirs(state: Path, me: str, now: float) -> str:
    from harness_core import leading

    with _kept(state, me) as kept:
        if kept is None or now < kept.get("mine", 0):
            return ""
        kept["mine"] = now + 3600
        said = leading.hint(state, (threads.machine(), me))
        kept["mine"] += 82_800 if said else 0
    return said


def _sent(payload: Mapping[str, Any], state: Path, me: str, now: float) -> str:
    name, args = asked(payload)
    if not name.endswith(SENDS):
        return ""
    got = _answer([payload.get("tool_response"), payload.get("result")])
    if got.get("delivery") not in ("queued", "started", "steered", "restarted"):
        return ""
    said = _queued(state, args, got)
    with suppress(OSError, sqlite3.Error, HarnessError, migration_view.Late):
        said = "\n".join(filter(None, [said, _stands(state, me, now, args, got)]))
        text, alone = args.get("message"), _apart(args, got) or args.get("attachments")
        if isinstance(text, str) and not alone and not _helper(payload):
            to = str(args.get("environmentId") or threads.machine()), str(got["threadId"])
            hint = _report(state, me, to, text, now)
            said = "\n".join(filter(None, [said, hint, _theirs(state, me, now)]))
    return said


def _stands(state: Path, me: str, now: float, args: Row, got: Row) -> str:
    if got.get("delivery") not in ("started", "queued"):
        return ""
    from harness_core import who_hears

    here = threads.machine()
    world = desk.glimpse(state, here)
    to = threads.follow(world.moves, (str(args.get("environmentId") or here), str(got["threadId"])))
    ask = next((one for one in world.asks if one.kind == desk.LIMIT and world.open(one) and threads.follow(world.moves, one.sender) == to), None)
    if not ask or ask.meanwhile == desk.AGAIN:
        return ""
    with _kept(state, me) as kept:
        if kept and now - kept.get("set", {}).get(to[1], 0) < OLD_S:
            return ""
    said = ""
    if to[0] == here:
        with _reader() as db:
            run = str(got.get("runId"))
            works = got["delivery"] == "queued" and db.execute(_ACTIVE, (to[1],)).fetchone()
            if works or (db.execute(_CHANGED, (run,)).fetchone() or [0])[0]:
                return ""
    else:
        said = f", as its machine has said {since(max(0.0, now - world.listed.get(to[0], now)))} ago"
    out = (
        f'"{ask.unit}" stands still since {desk.clock(ask.at)}{said}: {ask.text}. Your message is kept, and it reads that as soon as it goes on.'
        " So don't wait for it now, and send no second one."
    )
    lead = who_hears.leads(world, to)
    if lead == (here, me):
        return f"{out} You lead it."
    if lead:
        title = threads.one_line(world.titles.get(lead, ("", 0))[0], 90)
        out += f' If it can\'t wait, write to its lead "{title}": {neighbours.send(*lead, world.states.get(lead, ""))}.'
    return out


def _own(alone: str) -> str:
    if alone == _TASK:
        return "at one of its next steps, or in a turn of its own after the present one"
    return f"in a turn of its own after the present one, because {alone}"


def _queued(state: Path, args: Row, got: Row) -> str:
    if got.get("delivery") != "queued" or not isinstance(got.get("runId"), str):
        return ""
    to, run, here = str(got["threadId"]), str(got["runId"]), threads.machine()
    machine = str(args.get("environmentId") or here)
    alone = _apart(args, got)
    if machine != here:
        if alone:
            return f"Thread {to} gets your message {_own(alone)}. {_NOTHING}"
        if _elsewhere(state, machine, to):
            return f"Thread {to} reads your message at one of its next steps. {_NOTHING}"
        way = _call("promote_to_steer", environmentId=machine, threadId=to, queuedRunId=run, targetRunId="ACTIVE")
        ask = f'`t3_thread_read(environmentId="{machine}", threadId="{to}", limit=1)`'
        return f"Thread {to} gets your message when its present turn ends. {_NOTHING} If it can't wait: {way}, with the `activeRunId` of {ask}."
    with _reader() as db:
        queue, active = _queue(db, to)
        titles = dict(db.execute(_TITLES, (json.dumps([to]),)).fetchall())
    its = next((one for one in queue if one.run == run and not one.ready), None)
    if its is None:
        return ""
    name = f'"{threads.one_line(titles.get(to, ""), 90)}"'
    alone = alone or (its.alone if its.alone in (_FRESH, _DATA, _TASK) else "")
    if any(one.held for one in queue):
        return f"{name} was stopped, and nobody reads your message until somebody lets it go on."
    if not active:
        return f"No turn runs in {name}, so nobody reads your message now. It waits in T3's queue."
    if alone:
        return f"{name} gets your message {_own(alone)}. {_NOTHING}"
    sees = _looked(state, to)[1]
    older = sum(one.run != run and not one.ready for one in queue)
    after = f", after {older} that came before it" if older else ""
    when = "reads your message at one of its next steps" if sees else f"gets your message when its present turn ends{after}"
    if its.left:
        return f"{name} {when}. {_NOTHING} Leave it in the queue: `promote_to_steer` would take that thread back to {_whose(its.left)}."
    way = _call("promote_to_steer", threadId=to, queuedRunId=run, targetRunId=active)
    return f"{name} {when}. {_NOTHING}" + ("" if sees else f" If it can't wait: {way}.")


def _elsewhere(state: Path, machine: str, thread: str) -> bool:
    from harness_core.neighbours_list import THREADS, own

    with suppress(*neighbours.broken()), neighbours.opened(state, 0.1) as db:
        if db:
            said = own(db, machine).get(THREADS, (0, {}))[1]
            return thread in said.get("waits", {}).get("reads", ())
    return False


def after_sent(payload: Mapping[str, Any], state: Path) -> str:
    me = os.environ.get("T3CODE_THREAD_ID", "")
    if not me or not asked(payload)[0].endswith(SENDS) or not neighbours.switched_on():
        return ""
    return _in_time(lambda: _sent(payload, state, me, time.time()))


def _kept_of(state: Path, thread: str, what: Literal["shown", "read"]) -> Row:
    with suppress(OSError, ValueError, AttributeError):
        if at := _file(state, thread, "json"):
            its: object = json.loads(at.read_bytes()).get(what)
            return cast(Row, its) if isinstance(its, dict) else {}
    return {}


def held() -> set[str]:
    with _reader() as db:
        return {row[0] for row in db.execute(_ALL) if row[3]}


def everywhere(state: Path) -> Row:
    with _reader() as db:
        rows = db.execute(_ALL).fetchall()
    held = {id_ for id_, _, _, blocked, idle, _ in rows if blocked or idle}
    seen = {id_: {} if id_ in held else _kept_of(state, id_, "shown") for id_ in {row[0] for row in rows}}
    unread: dict[str, list[float]] = {}
    for id_, run, at, _, _, _ in rows:
        if run not in seen[id_]:
            unread.setdefault(id_, []).append(_seconds(at))
    reads: list[str] = []
    late_, now = list[str](), time.time()
    with suppress(FileNotFoundError), os.scandir(folder(state)) as inside:
        for one in inside:
            if not one.name.endswith(".next"):
                continue
            with suppress(FileNotFoundError):
                info = one.stat()
                late_ += [one.path] if info.st_mtime > now + 2 * EVERY_S else []
                reads += [one.name.removesuffix(".next")] if info.st_size else []
    for path in late_:
        with suppress(FileNotFoundError):
            os.utime(path, (now, now))
    return {
        "of": {id_: [len(at), min(at), int(id_ in held)] for id_, at in unread.items() if at},
        "reads": sorted(reads),
        "held": sorted({row[0] for row in rows if row[3]}),
        "left": sorted({id_ for id_, *_, left in rows if left} & unread.keys()),
    }


def _named(row: Row, now: float) -> str:
    n = row["n"]
    late = f", as of {since(gone)} ago" if (gone := now - row["heard"]) > 600 else ""
    held = ". It was stopped, so nobody reads them" if row["held"] else ""
    many = "1 unread message waits" if n == 1 else f"{n} unread messages wait"
    left = " Don't take them in with `promote_to_steer`: one of them would take the thread back to a provider it has left." if row.get("left") else ""
    return (
        f"{many} for {neighbours.called(row)} on {row['machine']}, the oldest for {since(now - row['at'])}{held}{late}.{left}"
        f" {_call('list', environmentId=row['environment'], threadId=row['thread'])}"
    )


def late(rows: Collection[Row], now: float) -> list[Row]:
    return sorted((row for row in rows if now - row["at"] > OLD_S), key=lambda row: row["at"])


def render(rows: Collection[Row], now: float, most: int = 10) -> list[str]:
    if not (found := late(rows, now)):
        return []
    out = [f"Messages wait in T3's queue for longer than 15 min: {len(found)} threads"]
    out += [f"  * {_named(row, now)}" for row in found[:most]]
    if len(found) > most:
        out.append(f"  * {len(found) - most} more: harness radar --json")
    return out


def brief(rows: Collection[Row], now: float, most: int = 3) -> list[str]:
    found = late(rows, now)
    out = [f"Waiting: {_named(row, now)}" for row in found[:most]]
    if len(found) > most:
        out.append(f"{len(found) - most} more threads have messages waiting: harness radar.")
    return out


_DESK_S: Final = 3600


def unread(state: Path, now: float) -> None:
    from harness_core import who_hears

    here, look = threads.machine(), threads.look(now)
    if not here or not look:
        return
    roots, of = {one.id: one.root for one in look.threads}, dict[str, list[Row]]()
    queues = neighbours.overview(state, [], now).get("queues", [])
    for row in late([row for row in queues if row["environment"] == here], now):
        if (root := roots.get(row["thread"])) and now - row["at"] > _DESK_S:
            of.setdefault(root, []).append(row)
    file = state / "waiting/unread.json"
    told = cast(list[str], files.read_state(file, default=[]))
    for root in sorted({*of, *told}):
        why = ""
        if rows := of.get(root):
            one, n = rows[0], len(rows) - 1
            since_ = time.strftime("%d %b %H:%M UTC", time.gmtime(one["at"]))
            also = f" The same with {n} more: `harness radar`." if n else ""
            why = (
                f'Nobody reads what waits for "{threads.one_line(one["title"], 50)}" since {since_}. Read it, then pass it on or drop it: '
                f"{_call('list', threadId=one['thread'])}.{also}"
            )
        part = f"unread.{hashlib.sha256(root.encode()).hexdigest()[:8]}"
        who_hears.matter(state, part, "UNREAD MESSAGES", why, folder=Path(root))
    if [*of] != told:
        file.parent.mkdir(0o700, exist_ok=True)
        files.atomic_write(file, json.dumps([*of]).encode())


def hook() -> None:
    event, state = sys.argv[2], Path(sys.argv[3]).parent
    acp = sys.argv[4:5] == ["acp"]
    agent = "".join(sys.argv[5 if acp else 4 :][:1])
    payload: Row = {}
    with suppress(ValueError, RecursionError):
        said: object = json.load(sys.stdin.buffer)
        payload = cast(Row, said) if isinstance(said, dict) else {}
    me = os.environ.get("T3CODE_THREAD_ID", "")
    if not me and agent == "codex" and isinstance(session := payload.get("session_id"), str):
        me = _in_time(lambda: t3_runs.thread_of("codex", session))
    later = text = ""
    if event in ("PostToolBatch", STEP):
        text = at_event(event, payload, state)
    elif (call := asked(payload))[0].endswith(CARD):
        got = [payload.get("tool_response"), payload.get("result")]
        later = text = _card(call[1], got, payload, agent)
    elif acp and me and neighbours.switched_on():
        later = said_once.once(_in_time(lambda: _sent(payload, state, me, time.time())))
    if acp and later and not _helper(payload) and neighbours.switched_on():
        _in_time(lambda: "" if tell(state, me, later) else "")
    from harness_core import inbox

    if acp:
        print("{}")
    elif text:
        name = "PostToolUse" if event == STEP else event
        inbox.emit(inbox.context(name, False, said_once.plain(text)))


def _card(args: Row, said: object, payload: Mapping[str, Any], agent: str) -> str:
    from harness_core import vault_take

    folders = cast(list[object], payload.get("workspacePaths") or [""])
    for one in ("files", "file", "secretRef"):
        if got := _answer(said, has=frozenset({"status", one})):
            return vault_take.card(args, got, str(payload.get("cwd") or folders[0]), agent)
    return ""


def tell(state: Path, me: str, text: str) -> bool:
    for _ in range(30 if me else 0):
        with _kept(state, me) as kept:
            if kept is not None:
                kept["notes"] = [*kept.get("notes", []), text][-3:]
                _next(state, me, time.time(), False)
                return True
        time.sleep(0.1)
    return False
