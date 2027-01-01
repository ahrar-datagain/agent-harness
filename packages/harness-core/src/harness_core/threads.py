import json
import os
import re
import sqlite3
import time
from collections.abc import Callable, Collection, Mapping
from contextlib import suppress
from datetime import UTC, datetime
from functools import cache, lru_cache
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final, NamedTuple, cast

from harness_core import paths, t3_runs
from harness_core.errors import HarnessError

type Address = tuple[str, str]

HEARD_S: Final = 86_400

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
    _THREADS: dict.fromkeys(("thread_id", "project_id", "title", "created_at", "payload_json"), "TEXT"),
    _MESSAGES: dict.fromkeys(("message_id", "thread_id", "role", "updated_at", "payload_json"), "TEXT"),
    _RUNS: {
        **dict.fromkeys(("thread_id", "status", "requested_at"), "TEXT"),
        **{"completed_at": "TEXT", "ordinal": "INTEGER", "payload_json": "TEXT"},
    },
    _REQUESTS: dict.fromkeys(("thread_id", "kind", "status", "created_at", "payload_json"), "TEXT"),
    _PROJECTS: dict.fromkeys(("project_id", "title", "workspace_root"), "TEXT"),
}
_FOR_WORK: Final[dict[str, Mapping[str, str]]] = {
    _PROJECTS: {name: "TEXT" for name in ("project_id", "workspace_root", "deleted_at", "archived_at")},
    _LINKS: {"environment_id": "TEXT"},
}
_INDEXES: Final = {
    _MESSAGES + "_latest_user_idx": ("thread_id", "updated_at", "message_id"),
    _RUNS + "_thread_ordinal_idx": ("thread_id", "ordinal"),
    _REQUESTS + "_thread_status_idx": ("thread_id", "status"),
}
_PROMPT_INDEXES: Final = {
    **_INDEXES,
    _THREADS + "_project_updated_idx": ("project_id", "updated_at"),
    _RUNS + "_recovery_idx": ("status", "thread_id"),
}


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
        "TEXT",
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
    return f"""CASE {row}.status WHEN 'queued' THEN 0 WHEN 'cancelled' THEN {_json(row, "startedAt")} IS NOT NULL ELSE 1 END"""


def started(row: str) -> str:
    fallback = f"CASE WHEN {row}.status <> 'cancelled' THEN {row}.requested_at END"
    return f"""CASE WHEN {began(row)} THEN coalesce({_json(row, "startedAt")}, {fallback}) END"""


_LATEST: Final = f"""
    coalesce((SELECT x.ordinal FROM {_RUNS} x INDEXED BY {_RUNS}_thread_ordinal_idx
               WHERE x.thread_id = o.thread_id AND {began("x")} ORDER BY x.ordinal DESC LIMIT 1),
             (SELECT max(x.ordinal) FROM {_RUNS} x INDEXED BY {_RUNS}_thread_ordinal_idx WHERE x.thread_id = o.thread_id))
"""


def asked(row: str) -> str:
    runs = f"{_RUNS} x INDEXED BY {_RUNS}_thread_ordinal_idx WHERE x.thread_id = {row}.thread_id"
    return f"""CASE WHEN {row}.status = 'queued' THEN (SELECT x.requested_at FROM {runs} AND x.status = 'queued' ORDER BY x.ordinal LIMIT 1)
        WHEN {row}.status IN ('preparing', 'starting') THEN max({row}.requested_at, coalesce({_json(row, "startedAt")}, ''),
             coalesce((SELECT x.completed_at FROM {runs} AND x.ordinal < {row}.ordinal AND {began("x")} ORDER BY x.ordinal DESC LIMIT 1), '')) END"""


CURRENT_TURN: Final = f"""{_RUNS} r INDEXED BY {_RUNS}_thread_ordinal_idx
    ON r.thread_id = o.thread_id AND r.ordinal = {_LATEST}"""
_ASKED: Final = f"""
    EXISTS (SELECT 1 FROM {_REQUESTS} q INDEXED BY {_REQUESTS}_thread_status_idx
             WHERE q.thread_id = o.thread_id AND q.status = 'pending' AND q.kind = 'user_input'
               AND CASE WHEN r.status = 'running' THEN coalesce({_json("q", "responseCapability.type")}, '') <> 'message'
                        ELSE r.status IN ('completed', 'interrupted')
                             AND q.created_at >= coalesce({_json("r", "startedAt")}, r.requested_at) END)
"""
CURRENT_STATE: Final = f"CASE WHEN {_ASKED} THEN 'waiting' ELSE r.status END"
RUNNING: Final = "running"
REQUESTED: Final = frozenset(("queued", "preparing", "starting"))
HANGS: Final = "hangs"
HANGS_S: Final = 3600


def stands(state: str, asked: float, now: float) -> str:
    return HANGS if state in REQUESTED and now - asked > HANGS_S else state


def _which(of: str) -> str:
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
OPEN_THREAD: Final = f"""{_json("t", "archivedAt")} IS NULL AND {_json("t", "deletedAt")} IS NULL
    AND coalesce({_json("t", "settledOverride")}, '') <> 'settled'"""
_OPEN: Final = _which(f"{DEPARTED} OR {OPEN_THREAD}")
_FOR_PROMPT: Final = _which(f"""
    t.thread_id IN (
        SELECT value FROM json_each(?1)
        UNION ALL
        SELECT c.thread_id FROM {_THREADS} c INDEXED BY {_THREADS}_project_updated_idx
         WHERE c.project_id = (SELECT project_id FROM {_THREADS} WHERE thread_id = ?2)
           AND (c.title LIKE '%captain%' OR {_json("c", "handoff.state")} IS NOT NULL
                OR c.thread_id IN (SELECT r.thread_id FROM {_RUNS} r INDEXED BY {_RUNS}_recovery_idx
                                    WHERE r.status IN ('queued', 'preparing', 'starting', 'running', 'waiting'))
                OR EXISTS (SELECT 1 FROM {_REQUESTS} q INDEXED BY {_REQUESTS}_thread_status_idx
                            WHERE q.thread_id = c.thread_id AND q.status = 'pending' AND q.kind = 'user_input'))
    ) AND ({DEPARTED} OR {OPEN_THREAD})""")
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
_STOP_REPLIES: Final = f"""
    SELECT k.value, r.requested_at, r.completed_at, m.created_at, m.updated_at, a.created_at, a.updated_at,
           {_json("m", "senderThreadId")}, {_json("m", "linkedSender.threadId")}, {_json("m", "linkedSender.environmentId")},
           {_json("m", "text")}, {_json("a", "text")}
      FROM json_each(?) k CROSS JOIN {_RUNS} r INDEXED BY {_RUNS}_thread_ordinal_idx
        ON r.thread_id = k.value AND r.ordinal = (SELECT max(x.ordinal) FROM {_RUNS} x INDEXED BY {_RUNS}_thread_ordinal_idx WHERE x.thread_id = k.value)
      CROSS JOIN {_MESSAGES} m ON m.message_id = (
          SELECT x.message_id FROM {_MESSAGES} x INDEXED BY {_MESSAGES}_latest_user_idx
           WHERE x.thread_id = k.value AND x.role = 'user' ORDER BY x.updated_at DESC LIMIT 1)
      CROSS JOIN {_MESSAGES} a ON a.message_id = (
          SELECT x.message_id FROM {_MESSAGES} x INDEXED BY {_MESSAGES}_thread_created_idx
           WHERE x.thread_id = k.value ORDER BY x.created_at DESC LIMIT 1)
     WHERE r.status = 'completed' AND r.run_id <> '' AND m.run_id = r.run_id AND a.run_id = r.run_id
       AND m.streaming = 0 AND a.streaming = 0 AND a.role = 'assistant' AND {_json("m", "createdBy")} = 'agent'
       AND {_json("m", "notification")} IS NULL AND {_json("m", "delegatedCompletion")} IS NULL
       AND NOT EXISTS (SELECT 1 FROM {_REQUESTS} q INDEXED BY {_REQUESTS}_thread_status_idx
                        WHERE q.thread_id = k.value AND q.status = 'pending')
       AND NOT EXISTS (SELECT 1 FROM {_MESSAGES} x INDEXED BY {_MESSAGES}_latest_user_idx
                        WHERE x.thread_id = k.value AND x.role = 'user' AND x.updated_at = m.updated_at AND x.message_id <> m.message_id)
       AND NOT EXISTS (
           SELECT 1 FROM {_MESSAGES} x INDEXED BY {_MESSAGES}_thread_created_idx
            WHERE x.thread_id = k.value AND x.created_at >= m.created_at AND x.message_id NOT IN (m.message_id, a.message_id)
            GROUP BY x.created_at
           HAVING count(x.message_id) <> 1 OR x.created_at <= m.updated_at OR x.updated_at >= a.created_at OR x.updated_at < x.created_at
               OR x.role <> 'assistant' OR x.run_id IS NOT r.run_id OR x.streaming <> 0 OR {_json("x", "text")} IS NULL)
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
_PUT_TO_REST: Final = _which(f"t.thread_id IN (SELECT value FROM json_each(?)) AND {_BY_T3}")
_RECENT: Final = f"""{_json("t", "updatedAt")} >= ? AND coalesce({_json("t", "lineage.relationshipToParent")}, '') <> 'subagent'"""
_LATELY: Final = f"""
    SELECT t.thread_id FROM {_THREADS} t
     WHERE {_json("t", "settledOverride")} = 'settled' AND {_RECENT}
       AND EXISTS (SELECT 1 FROM {_RECEIPTS} c WHERE c.command_id > 'server:auto-settle:' || t.thread_id || ':'
                      AND c.command_id < 'server:auto-settle:' || t.thread_id || ';')
"""
_QUOTES: Final = str.maketrans('`"', "''")
TICKET: Final = re.compile(r"\b[A-Z][A-Z0-9]{1,15}-[1-9]\d{0,5}\b")


class Thread(NamedTuple):
    id: str
    title: str
    project: str
    root: str
    folder: str
    branch: str
    parent: str
    finished: bool
    state: str
    last: float
    ticket: str
    began: float = 0
    asked: float = 0
    moving: bool = False
    ended: float = 0
    typed: float = 0
    created: float = 0
    helper: bool = False


RESTS: Final = frozenset(("completed", "interrupted", "new"))
BY_HAND: Final = frozenset(("interrupted", "cancelled"))
WAITS: Final = "waiting"
CLICK_S: Final = 86_400

_MOVED: Final = 2000


class Look(NamedTuple):
    machine: str
    threads: list[Thread]
    moved: dict[str, tuple[Address, str]]
    heard: dict[tuple[str, Address], float]
    trouble: str = ""
    left: Mapping[str, float] = MappingProxyType({})


def machine() -> str:
    try:
        at = paths.t3_home() / "userdata" / "environment-id"
        found = at.read_text().strip()
    except OSError, ValueError:
        return ""
    return found if re.fullmatch(r"[\w-]{1,64}", found) else ""


def one_line(text: object, most: int = 160) -> str:
    return _line(str(text or ""), most)


@lru_cache(1 << 14)
def _line(text: str, most: int) -> str:
    words = " ".join(text.split())
    clean = "".join(c for c in words if c.isprintable()).translate(_QUOTES)
    return clean if len(clean) <= most else clean[: most - 1] + "…"


def _seconds(text: object) -> float:
    with suppress(TypeError, ValueError):
        return datetime.fromisoformat(str(text)).timestamp()
    return 0.0


def _thread(row: tuple[Any, ...], about: list[Any], *, resolve: Callable[[str], str] = os.path.realpath) -> Thread:
    name, title, project, root, _, _, updated, state, newest, ended, began, since = row
    folder, branch, parent, kind = about
    known = TICKET.search(str(title or ""))
    return Thread(
        id=name,
        title=one_line(title),
        project=one_line(project, 80),
        root=resolve(root) if root else "",
        folder=resolve(folder) if folder else "",
        branch=one_line(branch, 200),
        parent=str(parent or ""),
        finished=kind == "subagent" and state in t3_runs.FINISHED,
        state=str(state or "new"),
        last=max(map(_seconds, (updated, newest, ended))),
        ticket=known[0] if known else "",
        began=_seconds(began),
        asked=_seconds(since),
        ended=_seconds(ended),
        helper=kind == "subagent",
    )


def moving() -> set[str]:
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
    return name in going or handoff in ("pending", "departing")


def _times(db: sqlite3.Connection, ids: str) -> dict[str, tuple[float, float]]:
    from harness_core import words

    sql = f"""
        SELECT t.thread_id, t.created_at, (SELECT m.updated_at FROM {_MESSAGES} m INDEXED BY {_MESSAGES}_latest_user_idx
            WHERE m.thread_id = t.thread_id AND m.role = 'user' AND {words.TYPED} ORDER BY m.updated_at DESC LIMIT 1)
        FROM json_each(?) k CROSS JOIN {_THREADS} t ON t.thread_id = k.value"""
    return {thread: (_seconds(created), _seconds(typed)) for thread, created, typed in db.execute(sql, (ids,))}


def look(since: float, *, prompt: str = "", also: Collection[str] = ()) -> Look | None:
    if not (here := machine()):
        return None
    functions = ["coalesce", "glob", "json_extract", "json_valid", "max"]
    if prompt:
        functions.append("like")
    try:
        with t3_runs.table_reader(_COLUMNS, _PROMPT_INDEXES if prompt else _INDEXES, functions=functions, queries=("open",)) as db:
            rows = db.execute(_FOR_PROMPT, (json.dumps([*also]), prompt)).fetchall() if prompt else db.execute(_OPEN).fetchall()
            begin = datetime.fromtimestamp(since, UTC).isoformat()[:19]
            ids = json.dumps([row[0] for row in rows])
            wrote = db.execute(_HEARD, (ids, begin)).fetchall()
            times = _times(db, ids)
    except OSError, sqlite3.OperationalError:
        return Look(here, [], {}, {}, "T3 cannot be read there now")
    except sqlite3.Error, HarnessError:
        return Look(here, [], {}, {}, "T3 there has a form that this harness cannot read")
    found: list[Thread] = []
    moved: dict[str, tuple[Address, str]] = {}
    left: dict[str, float] = {}
    going = moving() if rows else set[str]()
    for row in rows:
        about: list[Any] = json.loads(row[4] or "[null, null, null, null]")
        state, machine_, thread = json.loads(row[5] or "[null, null, null]")
        if state == "departed":
            if isinstance(machine_, str) and isinstance(thread, str):
                moved[row[0]] = (machine_, thread), str(about[0] or "")
                left[row[0]] = _seconds(row[6])
            continue
        created, typed = times[row[0]]
        one = _thread(row, about)._replace(created=created, typed=typed)
        if _leaves(one.id, state, going):
            one = one._replace(moving=True, state=WAITS if one.state in RESTS else one.state)
        found.append(one)
    last = sorted(moved, key=lambda one: -left[one])[:_MOVED]
    moved, left = {one: moved[one] for one in last}, {one: left[one] for one in last}
    return Look(here, found, moved, _wrote(here, wrote), left=left)


def _wrote(here: str, rows: Collection[tuple[Any, ...]]) -> dict[tuple[str, Address], float]:
    heard: dict[tuple[str, Address], float] = {}
    for to, local, linked, machine_, when in rows:
        sender = (str(machine_ or here), str(linked)) if linked else (here, str(local))
        heard[to, sender] = max(heard.get((to, sender), 0.0), _seconds(when))
    return heard


class StopReply(NamedTuple):
    sender: Address
    order: float
    ended: float


class Ends(NamedTuple):
    rests: dict[str, tuple[bool, str | StopReply]]
    heard: dict[tuple[str, Address], float]
    told: dict[tuple[str, Address], float]


def _parties(join: str, qualifier: str = "") -> str:
    between = f" {join} {qualifier}"
    return rf"{qualifier}(?:writers?(?:{between}reviewers?)?|reviewers?(?:{between}writers?)?|agents?)"


_STOP: Final = re.compile(r"(?:please )?(?:stop|halt)(?: (?:all |this |the |your )?(?:current )?(?:work|assignment|task))?(?: now| immediately)?!?")
_ATTRIBUTION: Final = re.compile(
    r"(?:the )?owner(?:['’]s (?:(?:exact )?words|message|(?:stop )?(?:request|order))|(?: has)?(?: just)? (?:said|says|asked|wrote))?"
    r"(?:,? verbatim)?(?: at \d{1,2}:\d{2}(?: (?-i:[A-Z]{2,5}))?)?:? "
    r"""["“](?:can\.? you |could you )?(?:please )?stop(?: now)?[.?!]?["”][.:]? """,
    re.I,
)
_ACTIVITY: Final = r"(?:submissions|starts|retries|edits|releases|checks|reports)"
_WIND_DOWN: Final = re.compile(
    r"(?:immediately )?(?:pass|relay|send) (?:the |this )?stop to (?:all )?(?:your |the )?(?:active )?"
    rf"{_parties('and')}(?: on this assignment)?"
    r"|stop (?:your (?:own )?|all )?(?:checks(?: and monitoring)?|monitoring)"
    rf"|no (?:new )?{_ACTIVITY}(?:,? (?:or |and )?{_ACTIVITY})*"
    r"|preserve (?:all )?existing work(?: and leave shared services alone)?|leave shared services alone"
    r"|no (?:further|more) reports?(?: (?:are )?(?:needed|required))?"
)
_PARTIES: Final = _parties("and", r"(?:both |all )?(?:the |my )?")
_PRESERVED: Final = r"(?:existing work(?: and shared services)?|shared services) (?:is |are |was |were |remain |remains )?(?:preserved|untouched|unchanged)"
_ACK: Final = re.compile(r"\s*(?:i\s+(?:have\s+)?)?stopped(?:\.(?=\s|$)|(?=\s*$))", re.I)
_CONFIRMED: Final = re.compile(
    rf"{_PARTIES} (?:is |was |are |were |had |have )?(?:already )?(?:finished|inactive|done|stopped|no longer active)"
    rf"|no {_parties('or')} (?:are|were) active"
    rf"|{_PRESERVED}(?: and {_PRESERVED})?"
    r"|i (?:have )?preserved existing work(?: and left shared services (?:alone|untouched))?"
    r"|i (?:have )?left (?:existing work and )?shared services (?:alone|untouched|unchanged)"
)


def _acknowledges(text: object) -> bool:
    if not isinstance(text, str) or not (ack := _ACK.match(text)):
        return False
    rest = " ".join(text[ack.end() :].lower().split())
    return not rest or all(_CONFIRMED.fullmatch(line) for line in rest.removesuffix(".").split(". "))


def _stop_order(text: object) -> bool:
    if not isinstance(text, str):
        return False
    body = " ".join(text.split())
    if prefix := _ATTRIBUTION.match(body):
        body = body[prefix.end() :]
    first, *rest = body.lower().removesuffix(".").split(". ")
    return bool(_STOP.fullmatch(first)) and all(_WIND_DOWN.fullmatch(line) for line in rest)


def _stop_reply(here: str, candidates: Mapping[str, str], now: float, row: tuple[Any, ...]) -> StopReply | None:
    name, start, end, created, updated, first, last, local, linked, machine_, order, reply = row
    if reply != candidates[name] or not _stop_order(order):
        return None
    when, ended = _seconds(updated), _seconds(end)
    if not (0 < _seconds(start) <= _seconds(created) <= when < _seconds(first) <= _seconds(last) <= ended <= now):
        return None
    if local and linked is None and machine_ is None:
        sender = here, local
    elif local is None and linked and machine_:
        sender = machine_, linked
    else:
        return None
    if sender == (here, name) or not all(isinstance(part, str) and "\t" not in part for part in sender):
        return None
    return StopReply(sender, when, ended)


def _stop_replies(here: str, candidates: Mapping[str, str], now: float) -> dict[str, StopReply]:
    if not candidates:
        return {}
    columns = {
        _RUNS: {**_COLUMNS[_RUNS], "run_id": "TEXT"},
        _MESSAGES: {**_END_COLUMNS[_MESSAGES], "run_id": "TEXT", "streaming": "INTEGER"},
        _REQUESTS: _COLUMNS[_REQUESTS],
    }
    indexes = {**_INDEXES, _MESSAGES + "_thread_created_idx": ("thread_id", "created_at", "message_id")}
    try:
        with t3_runs.table_reader(columns, indexes, functions=("count", "json_extract", "json_valid", "max")) as db:
            rows = db.execute(_STOP_REPLIES, (json.dumps([*candidates]),))
            return {row[0]: proof for row in rows if (proof := _stop_reply(here, candidates, now, row))}
    except OSError, sqlite3.Error, HarnessError:
        return {}


def _scheduled(names: str, now: float) -> set[str]:
    columns = {"scheduled_tasks": {"thread_id": "TEXT", "enabled": "INTEGER", "next_run_at": "TEXT"}}
    query = """SELECT thread_id, next_run_at FROM scheduled_tasks
                WHERE enabled = 1 AND next_run_at IS NOT NULL AND thread_id IN (SELECT value FROM json_each(?))"""
    try:
        with t3_runs.table_reader(columns, {}, functions=()) as db:
            return {name for name, at in db.execute(query, (names,)) if _seconds(at) > now}
    except OSError, sqlite3.Error, HarnessError:
        return set()


def ends(here: str, rests: Collection[str], open_: Collection[str], now: float) -> Ends:
    from harness_core import credential_text

    since, at = (datetime.fromtimestamp(x, UTC).isoformat()[:19] for x in (now - HEARD_S, now))
    names = json.dumps([*rests])
    with t3_runs.table_reader(
        *(_END_COLUMNS, _END_INDEXES),
        functions=(
            "coalesce",
            "json_array_length",
            "json_extract",
            "json_valid",
            "max",
        ),
    ) as db:
        left = db.execute(_LEFT, (names, at)).fetchall()
        wrote = db.execute(_HEARD, (names, since)).fetchall()
        reported = db.execute(_REPORTED, (json.dumps([*open_]), since, here)).fetchall()
    scheduled = _scheduled(names, now) if left else set[str]()
    replies = _stop_replies(here, {name: text for name, wakes, text in left if not wakes and name not in scheduled and _acknowledges(text)}, now)
    words: dict[str, tuple[bool, str | StopReply]] = {}
    for name, wakes, text in left:
        if name in replies:
            words[name] = False, replies[name]
            continue
        said = str(text or "")[:2000]
        plain = re.sub(r"[*#`|]+|\[([^\]]*)\]\([^)]*\)", r"\1", said)
        words[name] = bool(wakes) or name in scheduled, "" if credential_text.find(said) else one_line(plain, 240)
    told = {(to, (str(where), str(who))): _seconds(when) for to, where, who, when in reported}
    return Ends(words, _wrote(here, wrote), told)


REST_UNKNOWN: Final = "T3 cannot say right now which threads it put to rest"


def put_to_rest(names: Collection[str], since: float | None = None) -> list[Thread]:
    if not names and since is None:
        return []
    begin = datetime.fromtimestamp(since, UTC).isoformat()[:19] if since is not None else None
    try:
        return _automatic(names, begin)
    except HarnessError as exc:
        if exc.code != "t3_run_schema":
            raise
        functions = ("coalesce", "json_extract", "json_valid")
        with t3_runs.table_reader(_COLUMNS, _INDEXES, functions=functions) as db:
            named = f"SELECT 1 FROM {_THREADS} t WHERE t.thread_id IN (SELECT value FROM json_each(?)) AND {_SETTLED} LIMIT 1"
            recent = f"SELECT 1 FROM {_THREADS} t WHERE {_SETTLED} AND {_RECENT} LIMIT 1"
            if names and db.execute(named, (json.dumps(sorted(names)),)).fetchone():
                raise
            if begin and db.execute(recent, (begin,)).fetchone():
                raise
        return []


def _automatic(names: Collection[str], begin: str | None) -> list[Thread]:
    @cache
    def resolve(path: str) -> str:
        return os.path.realpath(path)

    columns: dict[str, Mapping[str, str]] = {
        **_COLUMNS,
        _RECEIPTS: {
            **dict.fromkeys(("command_id", "aggregate_kind", "aggregate_id"), "TEXT"),
            **{"command_type": "TEXT", "status": "TEXT", "result_sequence": "INTEGER"},
        },
    }
    indexes = {**_INDEXES, "idx_orch_command_receipts_aggregate": ("aggregate_kind", "aggregate_id")}
    functions = ("coalesce", "json_extract", "json_valid", "max")
    with t3_runs.table_reader(columns, indexes, functions=functions, queries=("open",)) as db:
        its = {*names}
        if begin is not None:
            its.update(name for (name,) in db.execute(_LATELY, (begin,)))
        rows = db.execute(_PUT_TO_REST, (json.dumps(sorted(its)),)).fetchall()
        stops, going = (rests([row[0] for row in rows]), moving()) if rows else ({}, set[str]())
        found: list[Thread] = []
        for row in rows:
            one = _thread(row, json.loads(row[4] or "[null, null, null, null]"), resolve=resolve)
            if (stop := stops.get(one.id)) and stop.at:
                one = one._replace(state="interrupted", last=max(one.last, stop.at))
            if _leaves(one.id, json.loads(row[5] or "[null]")[0], going):
                one = one._replace(state=WAITS, moving=True)
            found.append(one)
        return found


def over(names: Collection[str]) -> set[str]:
    asked = json.dumps([*names])
    functions = ("coalesce", "json_extract", "json_valid", "max")
    with t3_runs.table_reader(_COLUMNS, _INDEXES, functions=functions, queries=("open",)) as db:
        shut = {name for (name,) in db.execute(_SHUT, (asked,))}
        rows = db.execute(_NAMED, (asked,)).fetchall()
    some = [_thread(row, json.loads(row[4] or "[null, null, null, null]")) for row in rows]
    hang = {one.id for one in some if stands(one.state, one.asked, time.time()) == HANGS}
    stopped = {name for name, rest in rests(names).items() if rest.at}
    rest = {one.id for one in put_to_rest(shut) if not one.finished}
    return shut - rest | stopped | hang


PERSON: Final = "person"
AGENT: Final = "agent"
_BY_AGENT: Final = "Stopped by an agent"


class Rest(NamedTuple):
    at: float
    by: str
    why: str
    until: float


def rests(names: Collection[str]) -> dict[str, Rest]:
    here, found = machine(), dict[str, Rest]()
    columns: dict[str, Mapping[str, str]] = {
        _THREADS: dict.fromkeys(("thread_id", "payload_json"), "TEXT"),
        _RUNS: {**dict.fromkeys(("run_id", "thread_id", "status", "payload_json"), "TEXT"), "ordinal": "INTEGER"},
        _ITEMS: dict.fromkeys(("thread_id", "run_id", "type", "status", "updated_at", "payload_json"), "TEXT"),
    }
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
        by = "\t".join((str(there or here), str(by))) if by else AGENT if said.startswith(_BY_AGENT) else PERSON
        rest = Rest(_seconds(when), by if when else "", said.removeprefix(_BY_AGENT).removeprefix(": ") if by != PERSON else "", _seconds(until))
        if rest.at or rest.until:
            found[name] = rest
    return found


def follow(moved: Mapping[Address, Address], address: Address) -> Address:
    now, seen = address, {address}
    while then := moved.get(now):
        if then in seen:
            return address
        seen.add(now := then)
    return now


def _tables(said: object) -> list[dict[str, Any]]:
    many = cast(list[object], said) if isinstance(said, list) else [said]
    return [cast(dict[str, Any], one) for one in many if isinstance(one, dict)]


def linked(
    urls: Collection[str],
) -> tuple[dict[str, list[tuple[str, str]]], dict[str, float]]:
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
        for pull in _tables(json.loads(many or "[]")) + _tables(json.loads(one or "[]")):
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
    title: str
    text: str
    first: str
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
    columns: dict[str, Mapping[str, str]] = {
        _THREADS: dict.fromkeys(("thread_id", "title"), "TEXT"),
        _MESSAGES: dict.fromkeys(("message_id", "thread_id", "role", "updated_at", "payload_json"), "TEXT"),
    }
    indexes = {f"{_MESSAGES}_latest_user_idx": ("thread_id", "updated_at", "message_id")}
    functions = ("json_valid", "json_extract")
    with t3_runs.table_reader(columns, indexes, functions=functions) as db:
        row = db.execute(_CAME, (thread, message)).fetchone()
    return Came(*(str(one or "") for one in row)) if row else None


def about(thread: str) -> tuple[str, dict[str, Any]]:
    names = ("thread_id", "project_id", "payload_json")
    columns: dict[str, Mapping[str, str]] = {_THREADS: {one: "TEXT" for one in names}}
    asked = f"""SELECT t.project_id, {_json("t", "modelSelection")} FROM {_THREADS} t WHERE t.thread_id = ?"""
    with suppress(OSError, sqlite3.Error, HarnessError, ValueError):
        with t3_runs.table_reader(columns, {}, functions=("json_valid", "json_extract")) as db:
            row = db.execute(asked, (thread,)).fetchone()
        if row:
            model: object = json.loads(row[1] or "{}")
            return str(row[0]), cast(dict[str, Any], model) if isinstance(model, dict) else {}
    return "", {}


_WORKTREE: Final = r"""CASE WHEN json_valid(payload_json)
                THEN lower(rtrim(replace(trim(json_extract(payload_json, '$.worktreePath')), '\', '/'), '/')) END"""
_FOLDER_FUNCTIONS: Final = ("json_valid", "json_extract", "lower", "rtrim", "replace", "trim")


def got_a_folder(thread: str) -> bool:
    names = ("thread_id", "payload_json", "created_at")
    query = f"""SELECT thread_id FROM {_THREADS} WHERE {_WORKTREE} = (SELECT {_WORKTREE} FROM {_THREADS} WHERE thread_id = ?)
                 ORDER BY created_at, thread_id LIMIT 1"""
    columns: dict[str, Mapping[str, str]] = {_THREADS: dict.fromkeys(names, "TEXT")}
    with t3_runs.table_reader(columns, {}, functions=_FOLDER_FUNCTIONS) as db:
        return db.execute(query, (thread,)).fetchone() == (thread,)


def checkout_bindings(root: Path, until: float, *, container: Path | None = None) -> tuple[tuple[str, str], ...]:
    try:
        return _bindings(root, until, container, tracked=True)
    except HarnessError as exc:
        if exc.code != "t3_run_schema":
            raise
        return _bindings(root, until, container, tracked=False)


def _bindings(root: Path, until: float, container: Path | None, *, tracked: bool) -> tuple[tuple[str, str], ...]:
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
            for kind, key, workspace, raw in db.execute(query, (path, str(container) if container else None)):
                if kind == "thread" or workspace == path:
                    found.append((kind, key))
                    continue
                folders: object = json.loads(raw)
                if isinstance(folders, list) and any(item.get("path") == path for item in _tables(cast(list[object], folders))):
                    found.append((kind, key))
    return tuple(found)


def own_worktree(thread: str) -> tuple[Path, int] | None:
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
    try:
        with t3_runs.table_reader({_THREADS: {"thread_id": "TEXT", "created_at": "TEXT"}}, {}, functions=()) as db:
            row = db.execute(f"SELECT created_at FROM {_THREADS} WHERE thread_id = ?", (thread,)).fetchone()
    except OSError, sqlite3.Error, HarnessError:
        return 0
    return _seconds(row[0]) if row else 0


def edited(thread: str) -> list[str]:
    items = "orchestration_v2_projection_turn_items"
    nodes = "orchestration_v2_projection_nodes"
    columns: dict[str, Mapping[str, str]] = {
        items: {
            **dict.fromkeys(("thread_id", "type", "status", "node_id", "payload_json"), "TEXT"),
            "ordinal": "INTEGER",
        },
        nodes: dict.fromkeys(("thread_id", "node_id", "parent_node_id", "root_node_id"), "TEXT"),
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
    with t3_runs.table_reader(columns, indexes, functions=("json_valid", "json_extract")) as db:
        for (raw,) in db.execute(query, (thread,)):
            name, changes, skipped = json.loads(raw or "[null,null,null]")
            if skipped:
                continue
            for change in _tables(changes or {"path": name}):
                for path in (change.get("path"), change.get("oldPath")):
                    if isinstance(path, str) and path and "\0" not in path:
                        found.setdefault(path)
    return list(found)
