"""The threads of this machine as T3 has them, their edits, where the moved ones went, and who has written to whom.

It only reads, and one statement answers for all threads."""

import json
import os
import re
import sqlite3
import time
from collections.abc import Collection, Mapping
from contextlib import suppress
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final, NamedTuple, cast

from harness_core import paths, t3_runs
from harness_core.errors import HarnessError

type Address = tuple[str, str]
"""The environment and the thread, as T3's `t3_thread_send` takes them."""

HEARD_S: Final = 86_400
"""How far back it is read who has written to whom, where nobody has read it before."""

_THREADS: Final = "orchestration_v2_projection_threads"
_MESSAGES: Final = "orchestration_v2_projection_messages"
_RUNS: Final = "orchestration_v2_projection_runs"
_REQUESTS: Final = "orchestration_v2_projection_runtime_requests"
_ITEMS: Final = "orchestration_v2_projection_turn_items"
_PROJECTS: Final = "projection_projects"
_TALKS: Final = "orchestration_v2_projection_provider_threads"
_CHILDREN: Final = "orchestration_v2_projection_subagents"
_LINKS: Final = "peer_environment_links"
_RECEIPTS: Final = "orchestration_command_receipts"
_COLUMNS: Final[dict[str, Mapping[str, str]]] = {
    _THREADS: dict.fromkeys(
        ("thread_id", "project_id", "title", "payload_json"), "TEXT"
    ),
    _MESSAGES: dict.fromkeys(
        ("message_id", "thread_id", "role", "updated_at", "payload_json"), "TEXT"
    ),
    _RUNS: {
        **dict.fromkeys(("thread_id", "status", "requested_at"), "TEXT"),
        **{"completed_at": "TEXT", "ordinal": "INTEGER", "payload_json": "TEXT"},
    },
    _REQUESTS: dict.fromkeys(
        ("thread_id", "kind", "status", "created_at", "payload_json"), "TEXT"
    ),
    _PROJECTS: dict.fromkeys(("project_id", "title", "workspace_root"), "TEXT"),
}
# Not every T3 has these. Without them only the advice for new work knows less.
_FOR_WORK: Final[dict[str, Mapping[str, str]]] = {
    _PROJECTS: {
        name: "TEXT"
        for name in ("project_id", "workspace_root", "deleted_at", "archived_at")
    },
    _LINKS: {"environment_id": "TEXT"},
}
_INDEXES: Final = {
    _MESSAGES + "_latest_user_idx": ("thread_id", "updated_at", "message_id"),
    _RUNS + "_thread_ordinal_idx": ("thread_id", "ordinal"),
    _REQUESTS + "_thread_status_idx": ("thread_id", "status"),
}
"""The first leaves out the many answers. Without the last each thread costs a look at all questions."""


_END_COLUMNS: Final[dict[str, Mapping[str, str]]] = {
    _THREADS: _COLUMNS[_THREADS],
    _MESSAGES: {**_COLUMNS[_MESSAGES], "created_at": "TEXT"},
    _TALKS: dict.fromkeys(("thread_id", "updated_at", "payload_json"), "TEXT"),
    _CHILDREN: dict.fromkeys(
        (
            "thread_id",
            "child_thread_id",
            "completed_at",
            "completion_delivery_state",
            "payload_json",
        ),
        "TEXT",  # fmt: skip
    ),
}
_END_INDEXES: Final = {
    _MESSAGES + "_latest_user_idx": ("thread_id", "updated_at", "message_id"),
    _MESSAGES + "_thread_created_idx": ("thread_id", "created_at", "message_id"),
    _TALKS + "_thread_idx": ("thread_id",),
    _CHILDREN + "_thread_idx": ("thread_id", "started_at", "subagent_id"),
}


def _json(row: str, *names: str) -> str:
    wanted = ", ".join(f"'$.{name}'" for name in names)
    return f"CASE WHEN json_valid({row}.payload_json) THEN json_extract({row}.payload_json, {wanted}) END"


def began(row: str) -> str:
    """Whether a turn has begun. A message that waits in the queue has none yet, and one that was taken out of it never had. A
    damaged cancellation is no proof of a start and must not hide the previous turn."""
    return f"""CASE {row}.status WHEN 'queued' THEN 0 WHEN 'cancelled' THEN {_json(row, "startedAt")} IS NOT NULL ELSE 1 END"""


def started(row: str) -> str:
    """The start, also on older T3s. A cancellation without a recorded start proves nothing, even with unreadable JSON."""
    fallback = f"CASE WHEN {row}.status <> 'cancelled' THEN {row}.requested_at END"
    return f"""CASE WHEN {began(row)} THEN coalesce({_json(row, "startedAt")}, {fallback}) END"""


_LATEST: Final = f"""
    coalesce((SELECT x.ordinal FROM {_RUNS} x INDEXED BY {_RUNS}_thread_ordinal_idx
               WHERE x.thread_id = o.thread_id AND {began("x")} ORDER BY x.ordinal DESC LIMIT 1),
             (SELECT max(x.ordinal) FROM {_RUNS} x INDEXED BY {_RUNS}_thread_ordinal_idx WHERE x.thread_id = o.thread_id))
"""
"""The newest turn that has begun says if the thread works. Only without any it is the newest of all."""


def asked(row: str) -> str:
    """Since when a turn that hasn't begun could have: since it was asked for, or since the one before it ended if that was later. Of several
    in the queue the first counts, so no further message begins it anew."""
    runs = f"{_RUNS} x INDEXED BY {_RUNS}_thread_ordinal_idx WHERE x.thread_id = {row}.thread_id"  # fmt: skip
    return f"""CASE WHEN {row}.status = 'queued' THEN (SELECT x.requested_at FROM {runs} AND x.status = 'queued' ORDER BY x.ordinal LIMIT 1)
        WHEN {row}.status IN ('preparing', 'starting') THEN max({row}.requested_at, coalesce({_json(row, "startedAt")}, ''),
             coalesce((SELECT x.completed_at FROM {runs} AND x.ordinal < {row}.ordinal AND {began("x")} ORDER BY x.ordinal DESC LIMIT 1), '')) END"""


CURRENT_TURN: Final = f"""{_RUNS} r INDEXED BY {_RUNS}_thread_ordinal_idx
    ON r.thread_id = o.thread_id AND r.ordinal = {_LATEST}"""
"""Join one turn to each thread in o. A message behind a running turn is not another agent."""
_ASKED: Final = f"""
    EXISTS (SELECT 1 FROM {_REQUESTS} q INDEXED BY {_REQUESTS}_thread_status_idx
             WHERE q.thread_id = o.thread_id AND q.status = 'pending' AND q.kind = 'user_input'
               AND CASE WHEN r.status = 'running' THEN coalesce({_json("q", "responseCapability.type")}, '') <> 'message'
                        ELSE r.status IN ('completed', 'interrupted')
                             AND q.created_at >= coalesce({_json("r", "startedAt")}, r.requested_at) END)
"""
"""T3 never says that a turn waits for a person: with a question open it is `running`, or over already."""
CURRENT_STATE: Final = f"CASE WHEN {_ASKED} THEN 'waiting' ELSE r.status END"
"""A question of an earlier turn stays open for weeks, and its thread has gone on since."""
RUNNING: Final = "running"
REQUESTED: Final = frozenset(("queued", "preparing", "starting"))
"""For reporting, a requested turn has yet to begin. Placement reserves its own room."""
HANGS: Final = "hangs"
HANGS_S: Final = 3600


def stands(state: str, asked: float, now: float) -> str:
    """The same state, or that the thread hangs: its turn was `asked` for and has not begun in an hour. Nobody reads anything there. On 27
    December 2026 one began to hang, and in 36 hours other agents wrote it 38 messages. None of them is a sign of life."""
    return HANGS if state in REQUESTED and now - asked > HANGS_S else state


def _which(of: str) -> str:
    """With `message` in its question a turn that runs goes on without the answer, so it doesn't wait for a person."""
    return f"""
    WITH open AS MATERIALIZED (
      SELECT t.thread_id, t.project_id, t.title,
             {_json("t", "worktreePath", "branch", "lineage.parentThreadId", "lineage.relationshipToParent")} about,
             {_json("t", "handoff.state", "handoff.environmentId", "handoff.threadId")} gone,
             {_json("t", "updatedAt")} updated
        FROM {_THREADS} t WHERE {of})
    SELECT o.thread_id, o.title, p.title, p.workspace_root, o.about, o.gone, o.updated,
           {CURRENT_STATE}, r.requested_at, r.completed_at,
           {started("r")}, {asked("r")}
      FROM open o LEFT JOIN {_PROJECTS} p ON p.project_id = o.project_id
      LEFT JOIN {CURRENT_TURN}
"""


DEPARTED: Final = f"""{_json("t", "handoff.state")} IS 'departed'"""
"""T3 keeps a thread that has left, and says so still once somebody has closed or deleted that entry."""
OPEN_THREAD: Final = f"""{_json("t", "archivedAt")} IS NULL AND {_json("t", "deletedAt")} IS NULL
    AND coalesce({_json("t", "settledOverride")}, '') <> 'settled'"""
"""Settled is what a person or an agent has said of it."""
_OPEN: Final = _which(f"{DEPARTED} OR {OPEN_THREAD}")
_NAMED: Final = _which("t.thread_id IN (SELECT value FROM json_each(?))")
_SHUT: Final = f"""
    SELECT t.thread_id FROM json_each(?) k CROSS JOIN {_THREADS} t ON t.thread_id = k.value
     WHERE {DEPARTED} OR NOT ({OPEN_THREAD})
"""
_HEARD: Final = f"""
    SELECT m.thread_id, {_json("m", "senderThreadId")} here, {_json("m", "linkedSender.threadId")} there,
           {_json("m", "linkedSender.environmentId")} machine, max(m.updated_at)
      FROM json_each(?1) k CROSS JOIN {_MESSAGES} m INDEXED BY {_MESSAGES}_latest_user_idx
     WHERE m.thread_id = k.value AND m.updated_at >= ?2 AND m.role = 'user' AND coalesce(here, there) IS NOT NULL
     GROUP BY 1, 2, 3, 4
"""
_REPORTED: Final = f"""
    SELECT c.thread_id, coalesce({_json("c", "remoteChild.environmentId")}, ?3), coalesce(c.child_thread_id, {_json("c", "remoteChild.threadId")}) child,
           max(c.completed_at)
      FROM json_each(?1) k CROSS JOIN {_CHILDREN} c INDEXED BY {_CHILDREN}_thread_idx
     WHERE c.thread_id = k.value AND c.completed_at >= ?2 AND c.completion_delivery_state IN ('delivered', 'acknowledged') AND child IS NOT NULL
     GROUP BY 1, 2, 3
    UNION ALL
    SELECT m.thread_id, coalesce({_json("m", "notification.threads[0].environmentId")}, ?3), {_json("m", "notification.source.launchedThreadId")} launched,
           max(m.updated_at)
      FROM json_each(?1) k CROSS JOIN {_MESSAGES} m INDEXED BY {_MESSAGES}_latest_user_idx
     WHERE m.thread_id = k.value AND m.role = 'user' AND m.updated_at >= ?2 AND launched IS NOT NULL
     GROUP BY 1, 2, 3
"""
_LEFT: Final = f"""
    SELECT t.thread_id, coalesce({_json("t", "snoozedUntil")}, '') > ?2
                        OR EXISTS (SELECT 1 FROM {_TALKS} b INDEXED BY {_TALKS}_thread_idx
                                    WHERE b.thread_id = t.thread_id AND json_array_length(coalesce({_json("b", "pendingBackgroundTasks")}, '[]')) > 0),
           (SELECT {_json("m", "text")} FROM {_MESSAGES} m INDEXED BY {_MESSAGES}_thread_created_idx
             WHERE m.thread_id = t.thread_id AND m.role = 'assistant' ORDER BY m.created_at DESC LIMIT 1)
      FROM json_each(?1) k CROSS JOIN {_THREADS} t ON t.thread_id = k.value
"""
_RESTS: Final = f"""
    SELECT t.thread_id, {_json("t", "snoozedUntil")},
           (SELECT {_json("i", "updatedAt", "message", "stoppedBy.environmentId", "stoppedBy.threadId")}
              FROM {_ITEMS} i INDEXED BY {_ITEMS}_stop_request_idx
             WHERE i.type = 'run_interrupt_request' AND i.thread_id = t.thread_id AND i.status <> 'cancelled'
               AND coalesce({_json("i", "message")}, '') <> 'Stopped to send a new message'
               AND i.run_id = (SELECT x.run_id FROM {_RUNS} x INDEXED BY {_RUNS}_thread_ordinal_idx
                                WHERE x.thread_id = t.thread_id AND {began("x")} ORDER BY x.ordinal DESC LIMIT 1)
             ORDER BY i.updated_at DESC LIMIT 1)
      FROM json_each(?) k CROSS JOIN {_THREADS} t ON t.thread_id = k.value
"""
"""The Stop is on the newest turn that has begun, also if it was over. A new message is no Stop."""
_LINKED: Final = f"""
    SELECT t.thread_id, {_json("t", "pullRequests")} many, {_json("t", "branchPullRequest")} one,
           {_json("t", "archivedAt", "deletedAt", "settledOverride", "lineage.parentThreadId", "handoff.state", "handoff.environmentId", "handoff.threadId")}
      FROM {_THREADS} t
     WHERE coalesce(many, '[]') <> '[]' OR one IS NOT NULL
"""
_SETTLED: Final = f"""{_json("t", "settledOverride")} = 'settled' AND {_json("t", "archivedAt")} IS NULL AND {_json("t", "deletedAt")} IS NULL
         AND coalesce({_json("t", "handoff.state")}, '') <> 'departed'"""
_BY_T3: Final = f"""{_SETTLED}
         AND (SELECT c.command_type FROM {_RECEIPTS} c INDEXED BY idx_orch_command_receipts_aggregate
               WHERE c.aggregate_kind = 'thread' AND c.aggregate_id = t.thread_id AND c.status = 'accepted'
                 AND c.command_type IN ('thread.settle', 'thread.auto-settle')
               ORDER BY c.result_sequence DESC LIMIT 1) = 'thread.auto-settle'"""
"""The last order to settle it says who it was. T3's events go after some days, but not these receipts."""
_PUT_TO_REST: Final = _which(
    f"t.thread_id IN (SELECT value FROM json_each(?)) AND {_BY_T3}"
)
_RECENT: Final = f"""{_json("t", "updatedAt")} >= ? AND coalesce({_json("t", "lineage.relationshipToParent")}, '') <> 'subagent'"""
"""No children, unless somebody asks for them: they are the many, and their lead has what they did."""
_LATELY: Final = f"""
    SELECT t.thread_id FROM {_THREADS} t
     WHERE {_json("t", "settledOverride")} = 'settled' AND {_RECENT}
       AND EXISTS (SELECT 1 FROM {_RECEIPTS} c WHERE c.command_id > 'server:auto-settle:' || t.thread_id || ':'
                      AND c.command_id < 'server:auto-settle:' || t.thread_id || ';')
"""
"""A lead can have thousands of orders, so the number of T3's own says first if it ever was T3."""
_QUOTES: Final = str.maketrans('`"', "''")
TICKET: Final = re.compile(r"\b[A-Z][A-Z0-9]{1,15}-[1-9]\d{0,5}\b")


class Thread(NamedTuple):
    id: str
    title: str
    project: str
    root: str
    """The folder of the project."""
    folder: str
    """The thread's own worktree, if it has one."""
    branch: str
    parent: str
    finished: bool
    """A child of another thread that has done its task. A message to it would start a new one."""
    state: str
    last: float
    ticket: str
    began: float = 0
    """When its newest turn began. A message that waits in the queue has none."""
    asked: float = 0
    moving: bool = False
    """A click to move the thread is still outstanding. A message can prevent that move."""


RESTS: Final = frozenset(("completed", "interrupted", "new"))
"""How T3 calls the last turn of a thread that rests, also of one that was stopped (`BY_HAND`). One that has just moved has had no
turn at its new place."""
BY_HAND: Final = frozenset(("interrupted", "cancelled"))
"""How it calls the last turn if a person or an agent has stopped it. They had a reason, so nothing of ours starts it again, and who
leads it is told nothing. T3 notes who asked for each Stop: of 196 interrupted turns in ten days somebody had asked for every one.
`cancelled` is what a restart of T3 leaves, for the minute until T3 itself goes on with it."""
WAITS: Final = "waiting"
"""Who waits for a person: for the answer to a question, or for the click that moves them. After the click, a message to them
keeps them here, and what they do before it stays behind."""
CLICK_S: Final = 86_400
"""A card that nobody has pressed for so long counts as forgotten, and its thread as one that rests."""

_MOVED: Final = 2000
"""So many threads that have left are followed, those that left last. T3 keeps the entry of each one for ever."""


class Look(NamedTuple):
    machine: str
    threads: list[Thread]
    moved: dict[str, tuple[Address, str]]
    """Where a thread that has left is now, and its own worktree here if it had one."""
    heard: dict[tuple[str, Address], float]
    """The last time a thread of this machine got a message from another thread."""
    trouble: str = ""
    """Why T3 could not be read. Empty if it was."""
    left: Mapping[str, float] = MappingProxyType({})
    """When something last happened to one that has left: it left, or somebody closed its old entry."""


def machine() -> str:
    """T3's own ID of this machine. Empty without T3."""
    try:
        at = paths.t3_home() / "userdata" / "environment-id"
        found = at.read_text().strip()
    except OSError, ValueError:
        return ""
    return found if re.fullmatch(r"[\w-]{1,64}", found) else ""


def one_line(text: object, most: int = 160) -> str:
    """A name that somebody else has given, for a line of ours. Nothing in it can end the line or the quotes around it."""
    return _line(str(text or ""), most)


@lru_cache(1 << 14)
def _line(text: str, most: int) -> str:
    """The same files are named again at each look."""
    words = " ".join(text.split())
    clean = "".join(c for c in words if c.isprintable()).translate(_QUOTES)
    return clean if len(clean) <= most else clean[: most - 1] + "…"


def _seconds(text: object) -> float:
    with suppress(TypeError, ValueError):
        return datetime.fromisoformat(str(text)).timestamp()
    return 0.0


def _thread(row: tuple[Any, ...], about: list[Any]) -> Thread:
    name, title, project, root, _, _, updated, state, newest, ended, began, since = row
    folder, branch, parent, kind = about
    known = TICKET.search(str(title or ""))
    return Thread(
        id=name,
        title=one_line(title),
        project=one_line(project, 80),
        root=os.path.realpath(root) if root else "",
        folder=os.path.realpath(folder) if folder else "",
        branch=one_line(branch, 200),
        parent=str(parent or ""),
        finished=kind == "subagent" and state in t3_runs.FINISHED,
        state=str(state or "new"),
        last=max(map(_seconds, (updated, newest, ended))),
        ticket=known[0] if known else "",
        began=_seconds(began),
        asked=_seconds(since),
    )


def _going() -> set[str]:
    """Which threads rest here only until they are gone, as `harness move` has written it down. T3 itself knows nothing of a
    card before somebody has pressed it. Hooks ask as well, and all of `move` would take them a fifth of their time. A file can
    go meanwhile, or be damaged, and all others count. What was written longer ago is over, so of a thousand moves only the last
    few are read."""
    from harness_core import move_there

    since, going, files = time.time() - CLICK_S, set[str](), list[Path]()
    with suppress(OSError, HarnessError):
        files += (paths.resolve().state / "moves").glob("*.json")
    for file in files:
        with suppress(OSError):
            its = move_there.read(file) if file.stat().st_mtime > since else {}
            leaves = its.get("stage") in ("sending", "sent", "leaving", "card")
            at = its.get("at")
            if leaves and isinstance(at, int | float) and at > since:
                going.add(str(its.get("thread")))
    return going


def _leaves(name: str, handoff: object, going: Collection[str]) -> bool:
    """Whether a thread is here only until a click moves it."""
    return name in going or handoff in ("pending", "departing")


def look(since: float) -> Look | None:
    """All of it at one moment, with the messages since then. None if there is no T3 here."""
    if not (here := machine()):
        return None
    functions = ("coalesce", "json_extract", "json_valid", "max")
    try:
        with t3_runs.table_reader(
            _COLUMNS, _INDEXES, functions=functions, queries=("open",)
        ) as db:
            rows = db.execute(_OPEN).fetchall()
            begin = datetime.fromtimestamp(since, UTC).isoformat()[:19]
            ids = json.dumps([row[0] for row in rows])
            wrote = db.execute(_HEARD, (ids, begin)).fetchall()
    except OSError, sqlite3.OperationalError:
        return Look(here, [], {}, {}, "T3 cannot be read there now")
    except sqlite3.Error, HarnessError:
        return Look(
            here, [], {}, {}, "T3 there has a form that this harness cannot read"
        )
    found: list[Thread] = []
    moved: dict[str, tuple[Address, str]] = {}
    left: dict[str, float] = {}
    going = _going() if rows else set[str]()
    for row in rows:
        about: list[Any] = json.loads(row[4] or "[null, null, null, null]")
        state, machine_, thread = json.loads(row[5] or "[null, null, null]")
        if state == "departed":
            if isinstance(machine_, str) and isinstance(thread, str):
                moved[row[0]] = (machine_, thread), str(about[0] or "")
                left[row[0]] = _seconds(row[6])
            continue
        one = _thread(row, about)
        if _leaves(one.id, state, going):
            one = one._replace(moving=True, state=WAITS if one.state in RESTS else one.state)  # fmt: skip
        found.append(one)
    last = sorted(moved, key=lambda one: -left[one])[:_MOVED]
    moved, left = {one: moved[one] for one in last}, {one: left[one] for one in last}
    return Look(here, found, moved, _wrote(here, wrote), left=left)


def _wrote(here: str, rows: Collection[tuple[Any, ...]]) -> dict[tuple[str, Address], float]:  # fmt: skip
    heard: dict[tuple[str, Address], float] = {}
    for to, local, linked, machine_, when in rows:
        sender = (str(machine_ or here), str(linked)) if linked else (here, str(local))
        heard[to, sender] = max(heard.get((to, sender), 0.0), _seconds(when))
    return heard


class Ends(NamedTuple):
    rests: dict[str, tuple[bool, str]]
    """Of each thread that rests, whether something of its own wakes it: it has left something in the background, or somebody has put it away
    until a certain time. And its last words, as far as they fit into a line."""
    heard: dict[tuple[str, Address], float]
    """Who has written to them."""
    told: dict[tuple[str, Address], float]
    """When T3 itself has told a thread of the end of a helper, or of the first turn of one that it had launched. T3 often names no machine
    for one that is on the same."""


def ends(here: str, rests: Collection[str], open_: Collection[str], now: float) -> Ends:
    """What says whether a thread that rests owes its lead anything. The last words go to other machines, so one that looks like a password
    stays here. They are cut before they are looked at, because an answer can be as long as a book."""
    from harness_core import credential_text

    since, at = (datetime.fromtimestamp(x, UTC).isoformat()[:19] for x in (now - HEARD_S, now))  # fmt: skip
    names = json.dumps([*rests])
    with t3_runs.table_reader(
        *(_END_COLUMNS, _END_INDEXES),
        functions=(
            "coalesce",
            "json_array_length",
            "json_extract",
            "json_valid",
            "max",
        ),  # fmt: skip
    ) as db:
        left = db.execute(_LEFT, (names, at)).fetchall()
        wrote = db.execute(_HEARD, (names, since)).fetchall()
        reported = db.execute(_REPORTED, (json.dumps([*open_]), since, here)).fetchall()
    words: dict[str, tuple[bool, str]] = {}
    for name, wakes, text in left:
        said = str(text or "")[:2000]
        plain = re.sub(r"[*#`|]+|\[([^\]]*)\]\([^)]*\)", r"\1", said)
        words[name] = bool(wakes), "" if credential_text.find(said) else one_line(plain, 240)  # fmt: skip
    told = {(to, (str(where), str(who))): _seconds(when) for to, where, who, when in reported}  # fmt: skip
    return Ends(words, _wrote(here, wrote), told)


REST_UNKNOWN: Final = "T3 cannot say right now which threads it put to rest"


def put_to_rest(names: Collection[str], since: float | None = None) -> list[Thread]:
    """Those of this machine that T3 has settled by itself, and nobody else after it: of these names, and with `since` also all that
    changed later than that and are no children. A message takes one out of its rest. Whoever was settled by a person or an agent
    is not among them. A failed lookup raises so callers can keep their last picture and try again. T3 settles a child by itself
    once its result is there, and each thread that was begun from another machine whenever a turn of it ends. The thread doesn't
    say who it was. An older store needs no receipts if nobody settled is asked about, but a missing table of them must never
    turn a rest that T3 may have begun into a closure by hand."""
    if not names and since is None:
        return []
    begin = (
        datetime.fromtimestamp(since, UTC).isoformat()[:19]
        if since is not None
        else None
    )
    try:
        return _automatic(names, begin)
    except HarnessError as exc:
        if exc.code != "t3_run_schema":
            raise
        functions = ("coalesce", "json_extract", "json_valid")
        with t3_runs.table_reader(_COLUMNS, _INDEXES, functions=functions) as db:
            named = f"SELECT 1 FROM {_THREADS} t WHERE t.thread_id IN (SELECT value FROM json_each(?)) AND {_SETTLED} LIMIT 1"
            recent = (
                f"SELECT 1 FROM {_THREADS} t WHERE {_SETTLED} AND {_RECENT} LIMIT 1"
            )
            if names and db.execute(named, (json.dumps(sorted(names)),)).fetchone():
                raise
            if begin and db.execute(recent, (begin,)).fetchone():
                raise
        return []


def _automatic(names: Collection[str], begin: str | None) -> list[Thread]:
    """Somebody can stop a thread also after its last turn has ended by itself, and T3 still calls that turn completed. T3
    settles nobody who works, so each of them only rests, also after an error."""
    columns: dict[str, Mapping[str, str]] = {
        **_COLUMNS,
        _RECEIPTS: {
            **dict.fromkeys(("command_id", "aggregate_kind", "aggregate_id"), "TEXT"),
            **{"command_type": "TEXT", "status": "TEXT", "result_sequence": "INTEGER"},
        },
    }
    indexes = {**_INDEXES, "idx_orch_command_receipts_aggregate": ("aggregate_kind", "aggregate_id")}  # fmt: skip
    functions = ("coalesce", "json_extract", "json_valid", "max")
    with t3_runs.table_reader(
        columns, indexes, functions=functions, queries=("open",)
    ) as db:
        its = {*names}
        if begin is not None:
            its.update(name for (name,) in db.execute(_LATELY, (begin,)))
        rows = db.execute(_PUT_TO_REST, (json.dumps(sorted(its)),)).fetchall()
        stops, going = (rests([row[0] for row in rows]), _going()) if rows else ({}, set[str]())  # fmt: skip
        found: list[Thread] = []
        for row in rows:
            one = _thread(row, json.loads(row[4] or "[null, null, null, null]"))
            if (stop := stops.get(one.id)) and stop.at:
                one = one._replace(state="interrupted", last=max(one.last, stop.at))
            if _leaves(one.id, json.loads(row[5] or "[null]")[0], going):
                one = one._replace(state=WAITS, moving=True)
            found.append(one)
        return found


def over(names: Collection[str]) -> set[str]:
    """In which of these threads of this machine nobody works any more: somebody has settled, archived, deleted or stopped it, it has left,
    it is a child that has done its task, or it hangs. One that T3 has only put to rest goes on with the next message, and of one that T3
    doesn't have here nobody knows it."""
    asked = json.dumps([*names])
    functions = ("coalesce", "json_extract", "json_valid", "max")
    with t3_runs.table_reader(
        _COLUMNS, _INDEXES, functions=functions, queries=("open",)
    ) as db:
        shut = {name for (name,) in db.execute(_SHUT, (asked,))}
        rows = db.execute(_NAMED, (asked,)).fetchall()
    some = [_thread(row, json.loads(row[4] or "[null, null, null, null]")) for row in rows]  # fmt: skip
    hang = {
        one.id for one in some if stands(one.state, one.asked, time.time()) == HANGS
    }
    stopped = {name for name, rest in rests(names).items() if rest.at}
    rest = {one.id for one in put_to_rest(shut) if not one.finished}
    return shut - rest | stopped | hang


PERSON: Final = "person"
AGENT: Final = "agent"
"""Who has stopped a thread, where T3 doesn't say which one it was."""
_BY_AGENT: Final = "Stopped by an agent"


class Rest(NamedTuple):
    """Why a thread rests, as T3 has it. `at` is when somebody stopped its last turn, or 0, and `by` a `PERSON`, an `AGENT` or the
    address of one. `until` is when it wakes, if somebody has put it to sleep."""

    at: float
    by: str
    why: str
    until: float


def rests(names: Collection[str]) -> dict[str, Rest]:
    """Which of these threads of this machine somebody has stopped, or put to sleep, in one question. One that has gone on since is not
    among them. Somebody can also stop a turn that had ended by itself before, or with an error, and T3 keeps that on the turn
    as well."""
    here, found = machine(), dict[str, Rest]()
    columns: dict[str, Mapping[str, str]] = {
        _THREADS: dict.fromkeys(("thread_id", "payload_json"), "TEXT"),
        _RUNS: {**dict.fromkeys(("run_id", "thread_id", "status", "payload_json"), "TEXT"), "ordinal": "INTEGER"},
        _ITEMS: dict.fromkeys(("thread_id", "run_id", "type", "status", "updated_at", "payload_json"), "TEXT"),
    }  # fmt: skip
    indexes = {
        _RUNS + "_thread_ordinal_idx": ("thread_id", "ordinal"),
        _ITEMS + "_stop_request_idx": ("thread_id", "run_id"),
    }
    functions = ("coalesce", "json_extract", "json_valid")
    with t3_runs.table_reader(columns, indexes, functions=functions) as db:
        rows = db.execute(_RESTS, (json.dumps([*names]),)).fetchall()
    for name, until, stop in rows:
        when, said, there, by = json.loads(stop or "[null, null, null, null]")
        said = one_line(said, 400)
        by = "\t".join((str(there or here), str(by))) if by else AGENT if said.startswith(_BY_AGENT) else PERSON  # fmt: skip
        rest = Rest(_seconds(when), by if when else "", said.removeprefix(_BY_AGENT).removeprefix(": ") if by != PERSON else "", _seconds(until))  # fmt: skip
        if rest.at or rest.until:
            found[name] = rest
    return found


def follow(moved: Mapping[Address, Address], address: Address) -> Address:
    """Where a thread is now, however often it moved. T3 gives it a new ID each time, also on its way back, so this comes to
    an end. If a list of another machine leads in a circle all the same, a thread stays under the address that it has."""
    now, seen = address, {address}
    while then := moved.get(now):
        if then in seen:
            return address
        seen.add(now := then)
    return now


def _tables(said: object) -> list[dict[str, Any]]:
    """One or many, as T3 keeps them. What has another form is none."""
    many = cast(list[object], said) if isinstance(said, list) else [said]
    return [cast(dict[str, Any], one) for one in many if isinstance(one, dict)]


def linked(
    urls: Collection[str],
) -> tuple[dict[str, list[tuple[str, str]]], dict[str, float]]:
    """Of these pull requests the threads that have linked them in T3, each by its address and whether it is the `thread` or
    the `parent` of one that is closed. And which are merged or closed, and since when T3 knows it. GitHub takes big and small
    letters for the same. One that is closed is named also without a parent, so nobody says that there was none."""
    ways: dict[str, list[tuple[str, str]]] = {}
    over: dict[str, float] = {}
    if not urls or not (here := machine()):
        return ways, over
    columns: Mapping[str, str] = {"thread_id": "TEXT", "payload_json": "TEXT"}
    try:
        with t3_runs.table_reader(
            {_THREADS: columns},
            {},
            functions=("coalesce", "json_extract", "json_valid"),
        ) as db:
            rows = db.execute(_LINKED).fetchall()
    except OSError, sqlite3.Error, HarnessError:
        return ways, over
    same = {url.lower(): url for url in urls}
    for id_, many, one, about in rows:
        archived, deleted, settled, parent, state, there, thread = json.loads(about)
        gone = state == "departed" and there and thread
        closed = not gone and (archived or deleted or settled == "settled")
        way = (there, thread) if gone else (here, parent if closed else id_)
        for pull in _tables(json.loads(many or "[]")) + _tables(
            json.loads(one or "[]")
        ):
            if not (url := same.get(str(pull.get("url")).lower())):
                continue
            its = ways.setdefault(url, [])
            kind = "parent" if closed else "thread"
            if all(way) and (said := ("\t".join(way), kind)) not in its:
                its.append(said)
            for seen in _tables(pull.get("snapshot")):
                if seen.get("state") in ("merged", "closed"):
                    over[url] = max(over.get(url, 0.0), _seconds(seen.get("syncedAt")))
    return ways, over


def for_work() -> tuple[list[tuple[str, str]], list[str]]:
    """The projects, each with its ID and folder, and the machines whose T3 this one can start a thread in. A T3 that
    lacks one of these still says the other."""

    def ask(table: str, statement: str) -> list[tuple[Any, ...]]:
        with suppress(OSError, sqlite3.Error, HarnessError):
            columns = {table: _FOR_WORK[table]}
            with t3_runs.table_reader(columns, {}, functions=()) as db:
                return db.execute(statement).fetchall()
        return []

    projects = f"""SELECT project_id, workspace_root FROM {_PROJECTS}
                    WHERE deleted_at IS NULL AND archived_at IS NULL AND workspace_root <> ''"""
    links = ask(_LINKS, f"SELECT environment_id FROM {_LINKS} ORDER BY environment_id")
    return [(a, b) for a, b in ask(_PROJECTS, projects)], [id_ for (id_,) in links]


class Came(NamedTuple):
    """A message to a thread of this machine, as T3 has it. What T3 here doesn't know is empty."""

    title: str
    text: str
    first: str
    """The first message that this thread has ever got."""
    first_text: str


_CAME: Final = f"""
    SELECT t.title,
           (SELECT {_json("m", "text")} FROM {_MESSAGES} m WHERE m.message_id = ?2 AND m.thread_id = t.thread_id),
           f.message_id, {_json("f", "text")}
      FROM {_THREADS} t LEFT JOIN {_MESSAGES} f ON f.message_id =
           (SELECT m.message_id FROM {_MESSAGES} m INDEXED BY {_MESSAGES}_latest_user_idx
             WHERE m.thread_id = t.thread_id AND m.role = 'user' ORDER BY m.updated_at, m.message_id LIMIT 1)
     WHERE t.thread_id = ?1
"""


def came(thread: str, message: str) -> Came | None:
    """What a thread has just got, in one question. `message` can be empty. None if T3 here doesn't know the thread."""
    columns: dict[str, Mapping[str, str]] = {
        _THREADS: dict.fromkeys(("thread_id", "title"), "TEXT"),
        _MESSAGES: dict.fromkeys(("message_id", "thread_id", "role", "updated_at", "payload_json"), "TEXT"),
    }  # fmt: skip
    indexes = {f"{_MESSAGES}_latest_user_idx": ("thread_id", "updated_at", "message_id")}  # fmt: skip
    functions = ("json_valid", "json_extract")
    with t3_runs.table_reader(columns, indexes, functions=functions) as db:
        row = db.execute(_CAME, (thread, message)).fetchone()
    return Came(*(str(one or "") for one in row)) if row else None


def about(thread: str) -> tuple[str, dict[str, Any]]:
    """The project of one thread of this machine, by its ID, and the model that it works with. Empty if it isn't here."""
    names = ("thread_id", "project_id", "payload_json")
    columns: dict[str, Mapping[str, str]] = {_THREADS: {one: "TEXT" for one in names}}
    asked = f"""SELECT t.project_id, {_json("t", "modelSelection")} FROM {_THREADS} t WHERE t.thread_id = ?"""
    with suppress(OSError, sqlite3.Error, HarnessError, ValueError):
        with t3_runs.table_reader(
            columns, {}, functions=("json_valid", "json_extract")
        ) as db:
            row = db.execute(asked, (thread,)).fetchone()
        if row:
            model: object = json.loads(row[1] or "{}")
            return str(row[0]), cast(dict[str, Any], model) if isinstance(
                model, dict
            ) else {}
    return "", {}


# T3 has an index on just this (worktree_path_key_idx).
_WORKTREE: Final = r"""CASE WHEN json_valid(payload_json)
                THEN lower(rtrim(replace(trim(json_extract(payload_json, '$.worktreePath')), '\', '/'), '/')) END"""
_FOLDER_FUNCTIONS: Final = ("json_valid", "json_extract", "lower", "rtrim", "replace", "trim")  # fmt: skip


def got_a_folder(thread: str) -> bool:
    """Whether a worktree was made for this thread: it is the first one that works in it. Whoever only reads for somebody else sits in
    theirs, and in the root of the project everybody does."""
    names = ("thread_id", "payload_json", "created_at")
    query = f"""SELECT thread_id FROM {_THREADS} WHERE {_WORKTREE} = (SELECT {_WORKTREE} FROM {_THREADS} WHERE thread_id = ?)
                 ORDER BY created_at, thread_id LIMIT 1"""
    columns: dict[str, Mapping[str, str]] = {_THREADS: dict.fromkeys(names, "TEXT")}
    with t3_runs.table_reader(columns, {}, functions=_FOLDER_FUNCTIONS) as db:
        return db.execute(query, (thread,)).fetchone() == (thread,)


def checkout_bindings(
    root: Path, until: float, *, container: Path | None = None
) -> tuple[tuple[str, str], ...]:
    """Project roots must match exactly. Only linked worktrees can also have a T3 container. Older stores have no extra project
    folders, but still record the exact folders of projects and worktrees."""
    try:
        return _bindings(root, until, container, tracked=True)
    except HarnessError as exc:
        if exc.code != "t3_run_schema":
            raise
        return _bindings(root, until, container, tracked=False)


def _bindings(
    root: Path, until: float, container: Path | None, *, tracked: bool
) -> tuple[tuple[str, str], ...]:
    """A workspace of T3 can have several repositories. Only the folders that it has recorded count, never a common beginning or
    a folder inferred from it. A JSON text with a whole record in it is no folder."""
    names = ("thread_id", "payload_json", "archived_at", "deleted_at", "project_id")
    columns: dict[str, Mapping[str, str]] = {
        _THREADS: dict.fromkeys(names, "TEXT"),
        _PROJECTS: _FOR_WORK[_PROJECTS],
    }
    extra = "NULL"
    if tracked:
        columns[_PROJECTS] = {**columns[_PROJECTS], "tracked_folders_json": "TEXT"}
        extra = "tracked_folders_json"
    query = f"""
        SELECT 'project', project_id, workspace_root, {extra}
          FROM {_PROJECTS}
         WHERE archived_at IS NULL AND deleted_at IS NULL
           AND (workspace_root = ?1 OR {extra} <> '[]')
        UNION ALL
        SELECT 'thread', t.thread_id, NULL, NULL FROM {_THREADS} t JOIN {_PROJECTS} p ON t.project_id = p.project_id
         WHERE {_WORKTREE} IN (lower(?1), lower(?2)) AND {_json("t", "worktreePath")} IN (?1, ?2)
           AND p.archived_at IS NULL AND p.deleted_at IS NULL
           AND t.archived_at IS NULL AND t.deleted_at IS NULL
           AND {_json("t", "archivedAt")} IS NULL AND {_json("t", "deletedAt")} IS NULL
           AND {_json("t", "settledAt")} IS NULL AND {_json("t", "settledOverride")} IS NOT 'settled'
           AND {_json("t", "handoff.state")} IS NOT 'departed'
         ORDER BY 1, 2
    """
    found: list[tuple[str, str]] = []
    path = str(root)
    with t3_runs.table_reader(columns, {}, functions=_FOLDER_FUNCTIONS) as db:
        with t3_runs.deadline(db, until):
            for kind, key, workspace, raw in db.execute(
                query, (path, str(container) if container else None)
            ):
                if kind == "thread" or workspace == path:
                    found.append((kind, key))
                    continue
                folders: object = json.loads(raw)
                if isinstance(folders, list) and any(
                    item.get("path") == path
                    for item in _tables(cast(list[object], folders))
                ):
                    found.append((kind, key))
    return tuple(found)


def own_worktree(thread: str) -> tuple[Path, int] | None:
    """The worktree bound to just this open thread, and the first second of its life. A project root never counts. The owner and
    all its neighbours are looked at together, also idle threads."""
    names = ("thread_id", "payload_json", "created_at", "archived_at", "deleted_at")
    columns: dict[str, Mapping[str, str]] = {_THREADS: dict.fromkeys(names, "TEXT")}
    query = f"""
        SELECT t.thread_id, {_json("t", "worktreePath")}, t.created_at
          FROM {_THREADS} t
         WHERE {_WORKTREE} = (SELECT {_WORKTREE} FROM {_THREADS} WHERE thread_id = ?)
           AND t.archived_at IS NULL AND t.deleted_at IS NULL
           AND {_json("t", "settledAt")} IS NULL AND {_json("t", "settledOverride")} IS NOT 'settled'
           AND {_json("t", "handoff.state")} IS NOT 'departed'
         LIMIT 2
    """
    with t3_runs.table_reader(columns, {}, functions=_FOLDER_FUNCTIONS) as db:
        rows = db.execute(query, (thread,)).fetchall()
    if len(rows) != 1 or rows[0][0] != thread:
        return None
    _, folder, created = rows[0]
    if not isinstance(folder, str) or not os.path.isabs(folder):
        return None
    return Path(folder).resolve(), int(_seconds(created))


def born(thread: str) -> float:
    """When this thread of this machine began, or 0 if T3 doesn't say it."""
    try:
        with t3_runs.table_reader({_THREADS: {"thread_id": "TEXT", "created_at": "TEXT"}}, {}, functions=()) as db:  # fmt: skip
            row = db.execute(f"SELECT created_at FROM {_THREADS} WHERE thread_id = ?", (thread,)).fetchone()  # fmt: skip
    except OSError, sqlite3.Error, HarnessError:
        return 0
    return _seconds(row[0]) if row else 0


def edited(thread: str) -> list[str]:
    """Paths of this thread's own successful edits, most recent first. A tool of a native helper has another parent.

    Claude names one file. Codex can name several, and both names of a move. Leave the patch itself in T3.
    """
    items = "orchestration_v2_projection_turn_items"
    nodes = "orchestration_v2_projection_nodes"
    columns: dict[str, Mapping[str, str]] = {
        items: {
            **dict.fromkeys(
                ("thread_id", "type", "status", "node_id", "payload_json"), "TEXT"
            ),
            "ordinal": "INTEGER",
        },
        nodes: dict.fromkeys(
            ("thread_id", "node_id", "parent_node_id", "root_node_id"), "TEXT"
        ),
    }
    index = items + "_thread_type_idx"
    indexes = {index: ("thread_id", "type", "status")}
    query = f"""
        SELECT {_json("i", "fileName", "changes", "toolNonExecutionKind")}
          FROM {items} i INDEXED BY {index}
          JOIN {nodes} n ON n.node_id = i.node_id AND n.thread_id = i.thread_id
         WHERE i.thread_id = ? AND i.type = 'file_change' AND i.status = 'completed'
           AND n.parent_node_id = n.root_node_id
         ORDER BY i.ordinal DESC
    """
    found: dict[str, None] = {}
    with t3_runs.table_reader(
        columns, indexes, functions=("json_valid", "json_extract")
    ) as db:
        for (raw,) in db.execute(query, (thread,)):
            name, changes, skipped = json.loads(raw or "[null,null,null]")
            if skipped:
                continue
            for change in _tables(changes or {"path": name}):
                for path in (change.get("path"), change.get("oldPath")):
                    if isinstance(path, str) and path and "\0" not in path:
                        found.setdefault(path)
    return list(found)
