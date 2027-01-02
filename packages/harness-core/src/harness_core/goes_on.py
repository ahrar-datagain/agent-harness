import hashlib
import json
import platform
import re
import sqlite3
import time
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import cache
from itertools import chain, islice
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Literal, NamedTuple, cast

from harness_core import (
    credential_text,
    desk,
    host,
    migration_view,
    neighbours,
    paths,
    research_return,
    start_provider,
    t3_runs,
    threads,
    waiting,
    who_hears,
    workspace_policy,
)
from harness_core.desk import World
from harness_core.errors import HarnessError
from harness_core.threads import Address
from harness_core.words import TYPED

if TYPE_CHECKING:
    from harness_core.catalog import Catalog

WAIT_S: Final = 120
NEAR_S: Final = 1200
T3_S: Final = 600
SOON_S: Final = 3600
LATE_S: Final = 1200
EACH_S: Final = 300
RETRY_S: Final = 180
MINUTE_S: Final = 60
BEGINS_S: Final = 60
MOST: Final = 5
AGAIN_S: Final = 3600
TIMES: Final = 3
ROOM: Final = 80
FEW: Final = 60
LETTERS: Final = 200_000
KEPT_S: Final = 14 * 86_400
SAID_S: Final = 86_400
LONG_S: Final = 20
ANSWER_S: Final = 30
ENDS_S: Final = 600
STOPS_S: Final = 10

SOON, WAITS, ALONE, SENT, OVER = "soon", "waits", "alone", "sent", "over"
NAMES: Final = {"claudeAgent": "Claude", "codex": "Codex", "antigravity": "Gemini"}
_OLD_WAITS: Final = frozenset(f"only {name} may go on and it has no room" for name in NAMES.values())
GEMINI: Final = "antigravity"
OPEN: Final = (SOON, WAITS, ALONE)
CLOSED: Final = "it is settled"
EFFORTS: Final = frozenset(("effort", "reasoningEffort", "thought_level"))

_DDL: Final = """
CREATE TABLE IF NOT EXISTS desk_limits(
  run TEXT PRIMARY KEY, thread TEXT NOT NULL, stopped REAL NOT NULL, by TEXT NOT NULL, resets REAL NOT NULL,
  how TEXT NOT NULL, until REAL NOT NULL, why TEXT NOT NULL, goes TEXT NOT NULL DEFAULT '', at REAL NOT NULL DEFAULT 0,
  secret TEXT, busy REAL NOT NULL DEFAULT 0, pressed REAL NOT NULL DEFAULT 0
) STRICT, WITHOUT ROWID;
"""

_PROJECTS: Final = "projection_projects"
_THREADS: Final = "orchestration_v2_projection_threads"
_RUNS: Final = "orchestration_v2_projection_runs"
_ITEMS: Final = "orchestration_v2_projection_turn_items"
_REQUESTS: Final = "orchestration_v2_projection_runtime_requests"
_MESSAGES: Final = "orchestration_v2_projection_messages"
_SESSIONS: Final = "orchestration_v2_projection_provider_threads"
_COLUMNS: Final[dict[str, Mapping[str, str]]] = {
    _THREADS: dict.fromkeys(("thread_id", "project_id", "title", "payload_json"), "TEXT"),
    _PROJECTS: dict.fromkeys(("project_id", "workspace_root"), "TEXT"),
    _RUNS: {
        **dict.fromkeys(("run_id", "thread_id", "status", "requested_at"), "TEXT"),
        **{"completed_at": "TEXT", "payload_json": "TEXT", "ordinal": "INTEGER"},
    },
    _ITEMS: {
        **dict.fromkeys(("turn_item_id", "run_id", "thread_id", "type", "status"), "TEXT"),
        **{"payload_json": "TEXT", "ordinal": "INTEGER"},
    },
    _REQUESTS: dict.fromkeys(("thread_id", "status"), "TEXT"),
    _MESSAGES: dict.fromkeys(("message_id", "thread_id", "payload_json"), "TEXT"),
    _SESSIONS: dict.fromkeys(("thread_id", "payload_json"), "TEXT"),
}
_INDEXES: Final = {
    _RUNS + "_recovery_idx": ("status", "thread_id"),
    _RUNS + "_thread_ordinal_idx": ("thread_id", "ordinal"),
    _RUNS + "_thread_status_idx": ("thread_id", "status"),
    _ITEMS + "_run_ordinal_idx": ("run_id", "ordinal"),
    _ITEMS + "_thread_type_idx": ("thread_id", "type", "status"),
    _ITEMS + "_thread_ordinal_idx": ("thread_id", "ordinal", "turn_item_id"),
    _ITEMS + "_conversation_idx": ("thread_id", "ordinal", "type", "run_id"),
    _ITEMS + "_usage_limit_idx": ("thread_id",),
    _REQUESTS + "_thread_status_idx": ("thread_id", "status"),
    _SESSIONS + "_thread_idx": ("thread_id",),
}
_ITEM_ORDINALS: Final = (_ITEMS + "_run_ordinal_idx", _ITEMS + "_thread_ordinal_idx")
_REVIEW_INDEXES: Final = {
    **{name: keys for name, keys in _INDEXES.items() if name not in _ITEM_ORDINALS},
    _ITEMS + "_stop_request_idx": ("thread_id", "run_id"),
}
_FUNCTIONS: Final = (
    *("coalesce", "count", "glob", "json_array", "json_extract", "json_group_array"),
    *("json", "json_valid", "max", "min", "substr"),
)


def _json(row: str, *names: str) -> str:
    wanted = ", ".join(f"'$.{name}'" for name in names)
    return f"CASE WHEN json_valid({row}.payload_json) THEN json_extract({row}.payload_json, {wanted}) END"


_FILTERS: Final = ", ".join(f"'{code}'" for code in t3_runs.CONTENT_FILTER_CODES)
_BY_T3: Final = "limit-resume:"
_OURS: Final = "From the harness, not from your user. You stopped at "
_DID: Final = ", ".join(f"'{one}'" for one in t3_runs.WORK if one not in ("assistant_message", "compaction"))


def did_work(run_id: str) -> str:
    return f"EXISTS (SELECT 1 FROM {_ITEMS} w INDEXED BY {_ITEMS}_run_ordinal_idx WHERE w.run_id = {run_id} AND w.type IN ({_DID}))"


def _works(run: str) -> str:
    return f"({run}.status = 'completed' OR {did_work(f'{run}.run_id')})"


_UNREAD: Final = f"""
    SELECT json_array(count(*), min(x.requested_at)) FROM {_RUNS} x INDEXED BY {_RUNS}_thread_ordinal_idx
      LEFT JOIN {_MESSAGES} m ON m.message_id = {_json("x", "userMessageId")}
     WHERE x.thread_id = t.thread_id AND x.status = 'failed' AND x.ordinal <= r.ordinal AND x.ordinal > coalesce((
           SELECT max(y.ordinal) FROM {_RUNS} y INDEXED BY {_RUNS}_thread_ordinal_idx WHERE y.thread_id = t.thread_id AND y.ordinal <= r.ordinal
              AND CASE y.status WHEN 'completed' THEN 1 WHEN 'failed' THEN {_works("y")} AND EXISTS (
                  SELECT 1 FROM {_MESSAGES} n WHERE n.message_id = {_json("y", "userMessageId")}
                     AND substr({_json("n", "text")}, 1, {len(_OURS)}) = '{_OURS}') END), -1)
       AND substr(coalesce({_json("x", "userMessageId")}, ''), 1, {len(_BY_T3)}) <> '{_BY_T3}'
       AND substr(coalesce({_json("m", "text")}, ''), 1, {len(_OURS)}) <> '{_OURS}'
       AND EXISTS (SELECT 1 FROM {_ITEMS} e INDEXED BY {_ITEMS}_run_ordinal_idx
                    WHERE e.run_id = x.run_id AND e.type = 'error' AND {_json("e", "failure.class")} = 'usage_limit')
       AND NOT {_works("x")}
"""
_LAST: Final = f"""
    SELECT y.ordinal FROM {_RUNS} y INDEXED BY {_RUNS}_thread_ordinal_idx
     WHERE y.thread_id = t.thread_id AND y.ordinal <= r.ordinal AND {_works("y")} ORDER BY y.ordinal DESC LIMIT 1
"""
_BEHIND: Final = f"""
    json_array(
      (SELECT y.run_id FROM {_RUNS} y INDEXED BY {_RUNS}_thread_ordinal_idx WHERE y.thread_id = t.thread_id AND y.ordinal = ({_LAST})),
      (SELECT min(x.completed_at) FROM {_RUNS} x INDEXED BY {_RUNS}_thread_ordinal_idx
        WHERE x.thread_id = t.thread_id AND x.status = 'failed' AND x.ordinal <= r.ordinal AND x.ordinal >= coalesce(({_LAST}), 0)
          AND EXISTS (SELECT 1 FROM {_ITEMS} e INDEXED BY {_ITEMS}_run_ordinal_idx
                       WHERE e.run_id = x.run_id AND e.type = 'error' AND {_json("e", "failure.class")} = 'usage_limit')),
      json((SELECT json_group_array(DISTINCT i.run_id) FROM {_ITEMS} i INDEXED BY {_ITEMS}_thread_type_idx
        WHERE i.thread_id = t.thread_id AND i.type IN ('command_execution', 'dynamic_tool', 'subagent')
          AND i.status IN ('pending', 'running', 'waiting') AND coalesce({_json("i", "origin")}, '') <> 'app_owned')),
      json((SELECT json_group_array(json({_json("p", "pendingBackgroundTasks")})) FROM {_SESSIONS} p INDEXED BY {_SESSIONS}_thread_idx
        WHERE p.thread_id = t.thread_id)))
"""
_PAUSE: Final = "Harness is continuing this request on an available account"
_OLD: Final = "it was already waiting for more than an hour when first seen, so check the order before continuing"
_STOPS: Final = f"""
    SELECT t.thread_id, t.title,
           {_json("t", "providerInstanceId", "modelSelection", "archivedAt", "deletedAt", "settledOverride", "snoozedUntil", "handoff.state", "limitRecovery.runId", "limitRecovery.autoResume", "limitRecovery.snooze")},
           r.run_id, r.status, r.completed_at, {_json("r", "providerInstanceId")},
           (SELECT {_json("i", "failure.class", "failure.resetAt")} FROM {_ITEMS} i INDEXED BY {_ITEMS}_run_ordinal_idx
             WHERE i.run_id = r.run_id AND i.type = 'error' ORDER BY i.ordinal DESC LIMIT 1),
           (SELECT max(x.requested_at) FROM {_RUNS} x INDEXED BY {_RUNS}_thread_ordinal_idx WHERE x.thread_id = t.thread_id
               AND x.ordinal > r.ordinal AND x.status = 'queued' AND {_json("x", "queueHeld")} IS NOT 1 AND x.requested_at > r.completed_at),
           EXISTS (SELECT 1 FROM {_RUNS} x INDEXED BY {_RUNS}_thread_ordinal_idx WHERE x.thread_id = t.thread_id
                      AND x.status = 'queued' AND {_json("x", "queueHeld")} = 1),
           EXISTS (SELECT 1 FROM {_REQUESTS} q INDEXED BY {_REQUESTS}_thread_status_idx
                    WHERE q.thread_id = t.thread_id AND q.status = 'pending'),
           (SELECT json_group_array(DISTINCT {_json("f", "providerInstanceId")})
              FROM {_ITEMS} e INDEXED BY {_ITEMS}_thread_type_idx CROSS JOIN {_RUNS} f ON f.run_id = e.run_id
             WHERE e.thread_id = t.thread_id AND e.type = 'error' AND {_json("e", "failure.code")} IN ({_FILTERS})),
           (SELECT x.completed_at FROM {_RUNS} x INDEXED BY {_RUNS}_thread_ordinal_idx
             WHERE x.thread_id = t.thread_id AND x.ordinal <= r.ordinal AND x.status = 'completed' ORDER BY x.ordinal DESC LIMIT 1),
           CASE WHEN r.status = 'failed' THEN ({_UNREAD}) ELSE '[0,null]' END, {_BEHIND}, json_extract(k.value, '$[1]'), NOT coalesce(json_valid(m.payload_json), 0) OR ({TYPED}) OR {_json("r", "manualContinuationOfRunId")} IS NOT NULL,
           CASE WHEN r.status IN ('starting', 'interrupted') AND {_json("r", "startedAt")} IS NULL AND {_json("r", "workStartedAt")} IS NULL
            AND {_json("r", "userMessageId")} IS NOT NULL AND (SELECT CASE r.status WHEN 'starting' THEN count(*) = 0
              ELSE count(*) = 1 AND min({_json("i", "message")}) = '{_PAUSE}' END FROM {_ITEMS} i INDEXED BY {_ITEMS}_run_ordinal_idx
              WHERE i.run_id = r.run_id AND i.type = 'run_interrupt_request' AND i.status <> 'cancelled')
            THEN coalesce({threads.asked("r")}, r.requested_at) END, {_json("r", "modelSelection")},
           CASE WHEN r.ordinal = 1 THEN json_array(t.project_id, r.requested_at) END
      FROM json_each(?) k CROSS JOIN {_THREADS} t ON t.thread_id = json_extract(k.value, '$[0]')
      CROSS JOIN {_RUNS} r INDEXED BY {_RUNS}_thread_ordinal_idx ON r.thread_id = t.thread_id AND r.ordinal = (
           SELECT x.ordinal FROM {_RUNS} x INDEXED BY {_RUNS}_thread_ordinal_idx
            WHERE x.thread_id = t.thread_id AND x.run_id <> json_extract(k.value, '$[1]') AND {threads.began("x")} ORDER BY x.ordinal DESC LIMIT 1)
      LEFT JOIN {_MESSAGES} m ON m.message_id = {_json("r", "userMessageId")}
"""
_LIES: Final = f"""
    SELECT k.value, r.requested_at, {TYPED}, {_json("m", "text")}
      FROM json_each(?) k CROSS JOIN {_RUNS} r INDEXED BY {_RUNS}_thread_status_idx
        ON r.thread_id = k.value AND r.status IN ('queued', 'failed', 'starting', 'interrupted')
      CROSS JOIN {_MESSAGES} m ON m.message_id = {_json("r", "userMessageId")}
     WHERE r.status = 'queued' OR (r.status = 'failed' OR {_json("r", "startedAt")} IS NULL) AND r.ordinal > coalesce((
           SELECT y.ordinal FROM {_RUNS} y INDEXED BY {_RUNS}_thread_ordinal_idx
            WHERE y.thread_id = k.value AND {_works("y")} ORDER BY y.ordinal DESC LIMIT 1), -1)
     ORDER BY r.requested_at, r.ordinal
"""
_ORDER: Final = f"""
    SELECT {_json("m", "text")} FROM {_RUNS} r CROSS JOIN {_MESSAGES} m ON m.message_id = {_json("r", "userMessageId")}
     WHERE r.run_id = ?
       AND NOT EXISTS (SELECT 1 FROM {_RUNS} x INDEXED BY {_RUNS}_thread_ordinal_idx WHERE x.thread_id = r.thread_id AND x.ordinal > r.ordinal)
       AND (SELECT count(*) FROM {_ITEMS} i INDEXED BY {_ITEMS}_run_ordinal_idx WHERE i.run_id = r.run_id AND i.type = 'user_message') < 2
"""
_AS_IT_IS: Final = ", ".join((_json("t", "modelSelection"), "t.thread_id", _json("m", "text"), _json("r", "modelSelection")))
_QUEUED: Final = f"""
    SELECT r.run_id, {_AS_IT_IS} FROM {_RUNS} r INDEXED BY {_RUNS}_recovery_idx
      CROSS JOIN {_THREADS} t ON t.thread_id = r.thread_id
      CROSS JOIN {_MESSAGES} m ON m.message_id = {_json("r", "userMessageId")}
     WHERE r.status IN ('queued', 'preparing', 'starting', 'running', 'waiting') AND r.status = 'queued'
       AND {_json("t", "modelSelection.instanceId")} = ?1 AND {_json("r", "modelSelection.instanceId")} <> ?1
       AND {waiting.KEEPS} AND {_json("m", "context.guest")} IS NULL
       AND ({_json("m", "createdBy")} = 'agent' OR {_json("m", "scheduledTaskId")} IS NOT NULL OR m.message_id GLOB 'scheduled-task-message:*')
     ORDER BY r.requested_at, r.ordinal
"""
_LEFT: Final = f"""
    SELECT r.run_id, {_AS_IT_IS}
      FROM json_each(?) k CROSS JOIN {_THREADS} t ON t.thread_id = json_extract(k.value, '$[0]')
      CROSS JOIN {_RUNS} r INDEXED BY {_RUNS}_thread_status_idx ON r.thread_id = t.thread_id AND r.status = 'queued'
      CROSS JOIN {_MESSAGES} m ON m.message_id = {_json("r", "userMessageId")}
     WHERE {waiting.KEEPS} AND {_json("r", "modelSelection.instanceId")} = json_extract(k.value, '$[1]')
       AND {_json("t", "modelSelection.instanceId")} <> json_extract(k.value, '$[1]')
       AND ({_json("m", "createdBy")} = 'agent' OR EXISTS (
            SELECT 1 FROM {_RUNS} x INDEXED BY {_RUNS}_thread_ordinal_idx WHERE x.thread_id = t.thread_id
               AND {_json("x", "startedAt")} > r.requested_at
               AND {_json("x", "providerInstanceId")} = {_json("t", "modelSelection.instanceId")}))
     ORDER BY r.requested_at, r.ordinal
"""
_EMPTY: Final = f"""
    SELECT {_json("r", "providerInstanceId")} by, {_json("r", "modelSelection.model")} model, max(r.completed_at), {_json("i", "failure.resetAt")}
      FROM {_ITEMS} i INDEXED BY {_ITEMS}_usage_limit_idx CROSS JOIN {_RUNS} r ON r.run_id = i.run_id
     WHERE i.type = 'error' AND i.status = 'failed'
       AND CASE WHEN json_valid(i.payload_json) THEN json_extract(i.payload_json, '$.failure.class') = 'usage_limit' ELSE 0 END
     GROUP BY by, model
"""
_AFTER: Final = f"""
    SELECT k.value, {_json("x", "userMessageId", "startedAt")}, EXISTS (
          SELECT 1 FROM {_MESSAGES} m WHERE m.thread_id = r.thread_id AND m.message_id IN (
              'harness:limit:' || r.run_id || ':message', 'harness:resume:' || r.run_id || ':message'))
      FROM json_each(?) k CROSS JOIN {_RUNS} r ON r.run_id = k.value
      CROSS JOIN {_RUNS} x INDEXED BY {_RUNS}_thread_ordinal_idx ON x.thread_id = r.thread_id AND x.ordinal = (
           SELECT y.ordinal FROM {_RUNS} y INDEXED BY {_RUNS}_thread_ordinal_idx
            WHERE y.thread_id = r.thread_id AND y.ordinal > r.ordinal AND {threads.began("y")} ORDER BY y.ordinal LIMIT 1)
"""
_STILL_LAST: Final = f"""
    SELECT 1 FROM {_RUNS} r WHERE r.run_id = ? AND (r.status = 'failed' OR ?) AND NOT EXISTS (
        SELECT 1 FROM {_RUNS} x INDEXED BY {_RUNS}_thread_ordinal_idx
         WHERE x.thread_id = r.thread_id AND x.ordinal > r.ordinal
           AND ({threads.began("x")} OR (x.status = 'queued' AND {_json("x", "queueHeld")} IS NOT 1
                AND x.requested_at > r.completed_at AND x.requested_at > ?)))
"""
_HELD: Final = f"""
    SELECT k.value,
           EXISTS (SELECT 1 FROM {_RUNS} x INDEXED BY {_RUNS}_thread_ordinal_idx
                    WHERE x.thread_id = r.thread_id AND x.ordinal > r.ordinal AND {threads.began("x")}),
           EXISTS (SELECT 1 FROM {_RUNS} x INDEXED BY {_RUNS}_thread_ordinal_idx
                    WHERE x.thread_id = r.thread_id AND x.status = 'queued' AND {_json("x", "queueHeld")} = 1)
      FROM json_each(?) k CROSS JOIN {_RUNS} r ON r.run_id = k.value
"""


_ROOTS: Final = f"""
    SELECT k.value, p.workspace_root FROM json_each(?) k CROSS JOIN {_THREADS} t ON t.thread_id = k.value
      CROSS JOIN {_PROJECTS} p ON p.project_id = t.project_id
"""


class Way(NamedTuple):
    instance: str
    model: str
    options: tuple[str, ...] = ()


class Stop(NamedTuple):
    thread: str
    run: str
    title: str
    by: str
    now: Way
    effort: str
    at: float
    resets: float
    alone: str = ""
    stays: str = ""
    well: float = 0
    filtered: tuple[str, ...] = ()
    came: int = 0
    since: float = 0
    busy: bool = False
    behind: Literal["", "old", "fresh"] = ""
    stood: float = 0
    word: str = ""
    worded: float = 0
    begins: float = 0
    kept: tuple[str, ...] = ()
    notice: str = ""
    pending: str = ""
    research: research_return.Return | None = None

    @property
    def receipt(self) -> str:
        return (f"\tnotice:{self.notice}" if self.notice else "") + (self.research.receipt() if self.research else "")

    @property
    def first(self) -> float:
        return self.stood or self.at


class Step(NamedTuple):
    how: str
    until: float = 0
    why: str = ""
    way: Way | None = None


def _seconds(said: object) -> float:
    with suppress(TypeError, ValueError):
        return datetime.fromisoformat(str(said)).timestamp()
    return 0.0


_READS: Final = re.compile(
    r"""^\W*(?:(?:outside|second|final|last|fresh|independent|cross-provider)\s+)*
        (?:review(?:er|s)?|readers?|reading|reads|evaluation|attack)\b(?!['’]s)
      | ^\W*read\s*· | ·\s*reads\b
      | \b(?:low|medium|high|xhigh|max)\s*·\s*(?:(?:second|outside)\s+)*
        (?:reads|readers?|reviews?|reviewer|challenges|judges|evaluates)\b
      | ·\s*(?:outside|independent)\s+reader\b(?!['’]s)
      | \b(?:another\s+provider\s+than|independent\s+review|recheck|second\s+eyes)\b""",
    re.IGNORECASE | re.VERBOSE,
)
_WRITES: Final = re.compile(
    r"^(?!\W*(?:reader\s+of|reviews?|reads)\b)[^·]*\b(?:fix|repair)\b|"
    r"(?:^|[·,;:/(&–—-]|\b(?:and|then|also|but)\b)\s*(?:\w+ly\s+)?"
    r"(?:fix(?:es|ed|ing)?|(?:mend|repair)(?:s|ed|ing)?|(?:re)?build(?:s|ing)?|writ(?:es?|ing))\b(?!\s+nothing\b)",
    re.IGNORECASE,
)
_PINNED: Final = re.compile(
    r"\b(?:claude|opus|fable|sonnet|haiku|codex|astra|sol|gpt|gemini|neon)\b[^·();]{0,40}\bbecause\b",
    re.IGNORECASE,
)


_HOLDS: Final = "no other provider gets its conversation, because that holds something like a secret ({})"


def reads(title: str) -> bool:
    head, _, rest = title.partition(" · ")
    if rest and head.casefold() in ("writer", "reviewer"):
        return head.casefold() == "reviewer"
    if re.match(r"^reading [0-9a-f]{8} · ", title):
        return True
    return bool(_READS.search(title) and not _WRITES.search(title))


SECTION: Final = "moves"
_NAMED: Final = "its project has said that this thread never moves, because of what its history holds"
_UNREAD_RULE: Final = "the settings of its project can't be read, and they can say that it never moves"


def validate(raw: Mapping[str, Any]) -> tuple[str, ...]:
    ids: object = raw.get("stay", [])
    names = cast(list[object], ids) if isinstance(ids, list) else [None]
    if raw.keys() - {"stay"} or not all(isinstance(x, str) and neighbours.ADDRESS.fullmatch(x) for x in names):
        raise workspace_policy.invalid(".harness.toml", f"{SECTION}.stay", "expected_a_list_of_thread_ids")
    return tuple(map(str, names))


def never(thread: str, root: str) -> str:
    try:
        with workspace_policy.reader_scope():
            said_ = validate(workspace_policy.load_section(Path(root), SECTION)) if root else ()
    except OSError, ValueError, HarnessError:
        return _UNREAD_RULE
    return _NAMED if thread in said_ else ""


def reserved_for_readers() -> tuple[str, ...]:
    try:
        said_ = host.settings(paths.resolve()).get(SECTION, {})
    except HarnessError:
        return ()
    of = {name.lower(): instance for instance, name in NAMES.items()}
    return tuple(of[name] for name in said_.get(host.ONLY_READERS_TO, ()))


def _never(names: Collection[str]) -> dict[str, str]:
    with t3_runs.table_reader(_COLUMNS, _INDEXES, functions=_FUNCTIONS) as db:
        roots = dict(db.execute(_ROOTS, (json.dumps([*names]),)).fetchall())
    with workspace_policy.command_scope():
        return {name: why for name in names if (why := never(name, str(roots[name])) if roots.get(name) else _UNREAD_RULE)}


def stays(title: str) -> str:
    if _PINNED.search(title):
        return "its title says why it is with this provider"
    return ""


_NOTICE: Final = f"""
    SELECT k.value, x.run_id, r.completed_at, x.requested_at, r.run_id, {_json("r", "providerInstanceId")},
           CASE WHEN r.ordinal = 1 THEN json_array((SELECT t.project_id FROM {_THREADS} t WHERE t.thread_id = k.value), r.requested_at) END
      FROM json_each(?) k CROSS JOIN {_RUNS} x INDEXED BY {_RUNS}_thread_ordinal_idx ON x.thread_id = k.value AND x.ordinal = (
          SELECT max(y.ordinal) FROM {_RUNS} y INDEXED BY {_RUNS}_thread_ordinal_idx WHERE y.thread_id = k.value)
      CROSS JOIN {_RUNS} r INDEXED BY {_RUNS}_thread_ordinal_idx ON r.thread_id = k.value AND r.ordinal = x.ordinal - 1
      CROSS JOIN {_MESSAGES} m ON m.message_id = {_json("r", "userMessageId")} AND m.thread_id = r.thread_id
      LEFT JOIN {_MESSAGES} n ON n.message_id = {_json("x", "userMessageId")}
     WHERE x.status = 'completed' AND r.status = 'failed' AND (r.completed_at >= ? OR r.run_id IN (SELECT value FROM json_each(?)))
       AND NOT EXISTS (SELECT 1 FROM {_RUNS} q INDEXED BY {_RUNS}_thread_status_idx WHERE q.thread_id = k.value AND q.status = 'queued')
       AND NOT EXISTS (SELECT 1 FROM {_MESSAGES} a WHERE a.message_id = 'harness:limit:' || r.run_id || ':message')
       AND {_json("n", "delegatedCompletion")} IS NULL AND {_json("n", "createdBy")} IS NOT 'user'
       AND NOT EXISTS (SELECT 1 FROM {_ITEMS} i INDEXED BY {_ITEMS}_run_ordinal_idx WHERE i.run_id = r.run_id AND i.type = 'run_interrupt_request')
       AND {_json("x", "providerInstanceId")} = {_json("r", "providerInstanceId")}
       AND {_json("x", "delegatedCompletion")} IS NULL AND {_json("x", "manualContinuationOfRunId")} IS NULL
       AND {_json("m", "createdBy")} = 'agent' AND {_json("r", "manualContinuationOfRunId")} IS NULL
       AND (SELECT {_json("i", "failure.class")} FROM {_ITEMS} i INDEXED BY {_ITEMS}_run_ordinal_idx
             WHERE i.run_id = r.run_id AND i.type = 'error' ORDER BY i.ordinal DESC LIMIT 1) = 'usage_limit'
       AND (SELECT count(*) = 2 AND count(DISTINCT i.type) = 2 AND min(CASE
             WHEN i.type = 'checkpoint' THEN 1 WHEN i.type = 'notification' AND {_json("i", "source.kind")} = 'background_command'
               AND coalesce({_json("i", "source.commandCount")}, 1) = 1 THEN 1 ELSE 0 END)
              FROM {_ITEMS} i INDEXED BY {_ITEMS}_run_ordinal_idx WHERE i.run_id = x.run_id)
"""


def _verified(row: sqlite3.Row) -> bool:
    if row["how"] in OPEN and (row["why"].partition("\t")[2].startswith("notice:") or research_return.saved(row["why"])):
        return True
    return row["how"] in (WAITS, OVER) and row["why"] in _OLD_WAITS and not (row["at"] or row["until"] or row["pressed"] or row["goes"])


def masked(names: Collection[str], now: float, kept: Collection[sqlite3.Row] | None = None, *, recorded: bool = False) -> dict[str, str]:
    if not names:
        return {}
    rows = _rows(paths.resolve().state) if kept is None else kept
    wanted = set(names)
    verified = {row["run"]: row for row in rows if row["thread"] in wanted and _verified(row)}
    only = required(now)
    research = not only and not recorded and any(name.startswith("mcp:launch:") for name in names) and research_return.accepted(paths.resolve().state, now)
    since = datetime.fromtimestamp(now - SOON_S, UTC).isoformat() if only or research else None
    if since is None and not verified:
        return {}
    with t3_runs.table_reader(_COLUMNS, _INDEXES, functions=_FUNCTIONS) as db:
        matches = db.execute(_NOTICE, (json.dumps([*names]), since, json.dumps([*verified]))).fetchall()
    result: dict[str, str] = {}
    recorded_runs = {row["run"]: row["thread"] for row in rows} if recorded else {}
    fresh: set[str] = set()
    if research:
        failed = {run: (name, first) for name, _, _, _, run, _, first in matches if first and name.startswith("mcp:launch:") and run not in verified}
        orders, uncertain = research_return.returns(paths.resolve().state, failed, rows, now)
        fresh = orders.keys() - uncertain
    for name, notice, at, when, run, by, _ in matches:
        if not only and run not in verified and run not in fresh:
            continue
        if recorded and recorded_runs.get(run) != name:
            continue
        ended, requested = _seconds(at), _seconds(when)
        if not 0 < ended <= requested <= min(now, ended + ENDS_S):
            continue
        if was := verified.get(run):
            marker = was["why"].partition("\tresearch:")[0].partition("\t")[2]
            if (was["thread"], was["by"]) != (name, by) or marker and marker != f"notice:{notice}":
                continue
        result[name] = notice
    return result


def notices(state: Path, found: Collection[threads.Thread], now: float) -> dict[str, str]:
    kept = _rows(state)
    waiting = {row["thread"] for row in kept if _verified(row)}
    names = [one.id for one in found if one.state == "completed" and (one.last > now - SOON_S or one.id in waiting)]
    return masked(names, now, kept)


def stops(names: Collection[str], ours: Collection[str] = (), *, starting: bool = False, kept: Collection[sqlite3.Row] | None = None) -> dict[str, Stop]:
    only = required()
    hidden = masked(names, time.time(), kept)
    with t3_runs.table_reader(_COLUMNS, _INDEXES, functions=_FUNCTIONS) as db:
        rows = db.execute(_STOPS, (json.dumps([(name, hidden.get(name, "")) for name in names]),)).fetchall()
    failed = {run: (name, first) for name, _, _, run, status, *_, first in rows if first and status == "failed" and name.startswith("mcp:launch:")}
    returns, uncertain = research_return.returns(paths.resolve().state, failed, kept or (), time.time())
    if hidden and not only:
        confirmed = {row["run"] for row in kept or () if _verified(row)}
        uncertain.update(run for run, (name, _) in failed.items() if name in hidden and run not in returns and run not in confirmed)
    interrupted = [name for name, _, _, run, status, *_, asked, _, _ in rows if status == "interrupted" and run in ours and asked]
    automatic = {one.id for one in threads.put_to_rest(interrupted) if one.state == "interrupted" and not one.moving}
    found: dict[str, Stop] = {}
    for id_, title, about, run, status, ended, by, failure, newer, held, asks, filtered, well, unread, behind, notice, personal, asked, selected, _ in rows:
        on, model, archived, deleted, settled, snoozed, goes, of, resumes, rests = json.loads(about or "[]") or [None] * 10
        class_, again = json.loads(failure or "[null, null]")
        research = returns.get(run)
        strict = bool(only or research)
        pending = status if starting and asked and (status == "starting" or run in ours) else ""
        if pending:
            now = _way(json.loads(selected or "{}"), str(by))
            if not by or not now.model or not _seconds(asked):
                continue
        elif class_ == "usage_limit" and (status == "failed" or not strict and run in ours):
            now = _way(model, str(on))
        else:
            continue
        by_hand = (pending != "interrupted" and held or of == run and resumes == 0 and (strict or not rests)) and (pending or strict or run not in ours)
        alone = next(
            (
                why
                for is_, why in (
                    (archived or deleted or settled == "settled" and id_ not in automatic, CLOSED),
                    (_seconds(snoozed) > time.time(), "it is snoozed"),
                    (by_hand or notice and of == run and resumes == 0, "it was stopped by hand"),
                    ((strict or notice) and personal, "a person has chosen how it goes on"),
                    (run in uncertain, "the original research assignment is uncertain"),
                    (research and now != _way(json.loads(selected or "{}"), str(by)), "the model selection has changed"),
                    (asks, "it waits for an answer"),
                    (goes in ("pending", "departing", "departed"), "it is moving"),
                )
                if is_
            ),
            "",
        )
        found[id_] = Stop(
            *(id_, run, str(title or ""), str(by), now, _effort(now)),
            *(_seconds(asked if pending else ended), _seconds(again), alone),
            *("" if strict else stays(str(title or "")), _seconds(well), tuple(json.loads(filtered))),
            *(count := json.loads(unread))[:1],
            since=_seconds(count[1]),
            pending=pending,
            begins=at if not pending and (at := _seconds(newer)) > time.time() - BEGINS_S else 0,
            notice=notice,
            research=research,
            **_behind(behind),
        )
    return found


def _behind(said_: str) -> dict[str, Any]:
    last, stood, items, sessions = json.loads(said_)
    begun = {*items}
    for tasks in sessions:
        begun |= {task["runId"] for task in tasks or () if task.get("runId")}
    return {
        "behind": "fresh" if last in begun else "old" if begun else "",
        "stood": _seconds(stood),
    }


def _way(said_: object, instance: str) -> Way:
    model = cast(dict[str, Any], said_) if isinstance(said_, dict) else {}
    options: object = model.get("options")
    if isinstance(options, dict):
        pairs = [*cast(dict[str, Any], options).items()]
    else:
        rows = cast(list[dict[str, Any]], options if isinstance(options, list) else [])
        pairs = [(str(one["id"]), one["value"]) for one in rows]
    return Way(instance, str(model.get("model") or ""), tuple(f"{name}={value}" for name, value in pairs))


def _effort(way: Way) -> str:
    return next((x.partition("=")[2] for x in way.options if x.partition("=")[0] in EFFORTS), "")


_BUDGET: Final = 72_000
_HEAD: Final = 420
_OUTPUT: Final = 2000
_COMMANDS: Final = 60
_TALKS: Final = "user_message", "assistant_message", "proposed_plan", "error"


def _talk(kinds: Collection[str], order: Literal["", "DESC"]) -> str:
    return f"""
    SELECT i.turn_item_id, i.type, coalesce({_json("i", "text")}, {_json("i", "markdown")}, {_json("i", "failure.message")}, ''),
           coalesce({_json("i", "startedAt")}, {_json("i", "updatedAt")}, '')
      FROM {_ITEMS} i INDEXED BY {_ITEMS}_conversation_idx
     WHERE i.thread_id = ? AND i.type NOT IN ('command_execution', 'reasoning', 'file_change', 'file_search', 'web_search', 'dynamic_tool')
       AND i.type IN ({", ".join(f"'{one}'" for one in kinds)}) ORDER BY i.ordinal {order}
"""


_DONE: Final = f"""
    SELECT i.turn_item_id, {_json("i", "input")}, substr({_json("i", "output")}, -{_OUTPUT}),
           coalesce({_json("i", "startedAt")}, {_json("i", "updatedAt")}, '')
      FROM {_ITEMS} i INDEXED BY {_ITEMS}_thread_ordinal_idx
     WHERE i.thread_id = ? AND i.type = 'command_execution' ORDER BY i.ordinal DESC LIMIT {_COMMANDS}
"""
_HASH: Final = re.compile(r"(?:(?:mcp|thread):(?:[a-z-]+:)?)?(?:[0-9a-f]{7,64}|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})")
_HERE: Final = re.compile(r"localhost|127\.0\.0\.1|\[::1\]|/run/|//x:x@")
_GUESSED: Final = ("possible", "password", "dsn")
_PLACE: Final = re.compile(r"[\w./-]+\.[A-Za-z]{1,5}:\d+(?:[-–:,]\d+)*")
_BOLD: Final = re.compile(r"(\*+|_+)[A-Za-z]+(?:-[A-Za-z]+)*")
_IS: Final = re.compile(r"(?i)\b(?:pass\w+|pwd)\b(?:(?!\b(?:is|was|are)\b)[^\"'`“”‘’*_:=\n]){1,60} ?\b(?:is|was|are) \Z")
_GOES: Final = re.compile(r" (?!and\b)[a-z]")


class Part(NamedTuple):
    kind: str
    text: str
    at: str


_WHERE: Final = {
    "user_message": "in the message that came in at",
    "assistant_message": "in what it said itself at",
    "proposed_plan": "in its plan of",
    "command_execution": "in the command of",
    "queued": "in the message that waits for it since",
}


def handed_on(*all_: Iterable[tuple[str, Part]]) -> list[Part]:
    left, got = _BUDGET, dict[str, Part]()
    for id_, one in chain(*all_):
        if left <= _HEAD:
            break
        size = len(json.dumps(one.text, ensure_ascii=False).encode(errors="replace")) + _HEAD
        if id_ not in got and size <= left:
            got[id_], left = one, left - size
    return [*got.values()]


def _machine(value: str) -> bool:
    value = value.strip("*_.,:;()")
    if not any(map(str.isalpha, value)):
        return False
    try:
        machines: object = host.settings(paths.resolve()).get("machines", {})
    except HarnessError:
        machines = {}
    names = [platform.node(), *(cast(dict[str, object], machines) if isinstance(machines, dict) else ())]
    return any(f"-{name}".endswith(f"-{value}") for name in names)


def _says(text: str, one: credential_text.Found, before: str) -> bool:
    word = text[one.start : one.end]
    if one.kind == "password":
        plain = word.isalpha() and word.islower()
        return plain and bool(_IS.search(before) and _GOES.match(text, one.end))
    bold = _BOLD.fullmatch(word) if one.kind.startswith("possible") else None
    line = text[one.end : one.end + 200].partition("\n")[0]
    return bold is not None and bold[1] in line


def secret(text: str) -> str:
    for one in credential_text.find(text):
        value, before = text[one.start : one.end].strip("\"'` "), text[max(0, one.start - 80) : one.start]
        if (
            one.sure
            and not (one.kind.startswith("possible") and (_HASH.fullmatch(value) or _PLACE.fullmatch(value) or _machine(value)))
            and not (one.kind.startswith(_GUESSED) and _HERE.search(before + text[one.start : one.end + 80]))
            and not _says(text, one, before)
        ):
            return one.kind
    return ""


def conversation(thread: str) -> tuple[bool, str]:
    with t3_runs.table_reader(_COLUMNS, _INDEXES, functions=_FUNCTIONS) as db:

        def talk(order: Literal["", "DESC"], *kinds: str) -> Iterator[tuple[str, Part]]:
            rows = db.execute(_talk(kinds, order), (thread,))
            return ((id_, Part(*one)) for id_, *one in rows)

        sides = "user_message", "assistant_message"
        said = [one.text for _, one in islice(talk("", *sides), FEW)]
        short = len(said) < FEW and sum(map(len, said)) < LETTERS
        ends = (*(talk("DESC", one) for one in sides), talk("", sides[0]))
        firm = [one for each in ends for one in islice(each, 1)]
        done = ((id_, Part("command_execution", f"{a or ''}\n{b or ''}", at)) for id_, a, b, at in db.execute(_DONE, (thread,)))
        return short, _found(handed_on(firm, islice(done, 1), talk("DESC", *_TALKS), done))


def waits_with(thread: str) -> str:
    with t3_runs.table_reader(_COLUMNS, _INDEXES, functions=_FUNCTIONS) as db:
        rows = db.execute(_LIES, (json.dumps([thread]),)).fetchall()
    return _found(Part("queued", text or "", at) for _, at, _, text in rows)


def _found(parts: Iterable[Part]) -> str:
    for one in parts:
        if kind := secret(one.text):
            at, where = _seconds(one.at), _WHERE.get(one.kind, "in an error of")
            when = time.strftime("%d %b %H:%M %Z", time.localtime(at)) if at else "an unknown time"
            return f"{kind}, {where} {when}"
    return ""


def first_reply(thread: str) -> str:
    query = f"""
        SELECT {_json("r", "modelSelection.model")}
          FROM {_RUNS} r INDEXED BY {_RUNS}_thread_status_idx
          CROSS JOIN {_RUNS} x ON x.run_id = {_json("r", "manualContinuationOfRunId")} AND x.thread_id = r.thread_id
          CROSS JOIN {_MESSAGES} m ON m.message_id = {_json("x", "userMessageId")}
         WHERE r.thread_id = ? AND r.status IN ('starting','running') AND {_json("r", "userMessageId")} = 'harness:resume:' || x.run_id || ':message'
           AND {_json("x", "modelSelection.model")} <> {_json("r", "modelSelection.model")} AND {TYPED}
    """
    with t3_runs.table_reader(_COLUMNS, _INDEXES, functions=_FUNCTIONS) as db:
        row = db.execute(query, (thread,)).fetchone()
    return f"In your first reply, mention briefly that {row[0]} is continuing because the chosen model was unavailable." if row else ""


def typed(names: Collection[str]) -> dict[str, float]:
    with t3_runs.table_reader(_COLUMNS, _INDEXES, functions=_FUNCTIONS) as db:
        rows = db.execute(_LIES, (json.dumps([*names]),)).fetchall()
    return {thread: _seconds(at) for thread, at, typed_, _ in reversed(rows) if typed_}


@dataclass
class Room:
    catalog: Catalog
    lines: list[str]
    empty: dict[str, float] = field(default_factory=dict[str, float])

    def has(self, way: Way, *, review_return: bool = False) -> bool:
        from harness_core import places, roster_advice

        since = self.empty.get(way.instance, 0.0)
        return way.instance in self.catalog.ready() and roster_advice.has_room(
            self.catalog, way.instance, way.model, places.FULL if review_return else ROOM, since
        )

    def others(self, stop: Stop) -> list[Way]:
        choices = self.beside(stop.now.instance, stop.effort)
        if not stop.pending:
            return choices
        from harness_core.catalog import version_key

        model = version_key(stop.now.model)
        same = [stop.now._replace(instance=i) for i, _, m in self.catalog.models() if i != stop.by and m == model]
        return [*dict.fromkeys((*same, *choices))]

    def beside(self, own: str, effort: str) -> list[Way]:
        from harness_core.catalog import nearest

        found: dict[str, Way] = {}
        for selector in self.lines:
            instance, _, line = selector.partition("/")
            if instance == own or instance in found:
                continue
            said = self.catalog.resolve(instance, line, effort or None)
            if said.get("code") == "effort_unsupported":
                said = self.catalog.resolve(instance, line, nearest(effort, said["efforts"]))
            if said["ok"]:
                its = said["target"]
                options = tuple(f"{k}={v}" for k, v in its.get("options", {}).items())
                found[instance] = Way(instance, its["model"], options)
        return [*found.values()]


def _selection_reader(review_return: bool) -> AbstractContextManager[sqlite3.Connection]:
    indexes = _REVIEW_INDEXES if review_return else _INDEXES
    return t3_runs.table_reader(_COLUMNS, indexes, functions=_FUNCTIONS, review_return=review_return)


def limits(*, review_return: bool = False) -> dict[tuple[str, str], tuple[float, float]]:
    from harness_core.catalog import version_key

    tables, index = {name: _COLUMNS[name] for name in (_RUNS, _ITEMS)}, _ITEMS + "_usage_limit_idx"
    narrow = t3_runs.table_reader(tables, {index: _INDEXES[index]}, functions=_FUNCTIONS)
    with _selection_reader(review_return) if review_return else narrow as db:
        return {(str(by), version_key(str(model))): (_seconds(at), _seconds(reset)) for by, model, at, reset in db.execute(_EMPTY)}


def room(*, refresh: bool = True, review_return: bool = False) -> Room:
    from harness_core import limits_read, roster_advice
    from harness_core.catalog import Catalog

    empty: dict[str, float] = {}
    for (by, _), (at, _) in limits(review_return=review_return and not refresh).items():
        empty[by] = max(empty.get(by, 0), at)
    catalog = limits_read.fresh(paths.resolve(), Catalog(), empty, ROOM) if refresh else Catalog()
    lines = roster_advice.Advice(catalog).policy.orders["writer"]["lines"]
    return Room(catalog, lines, empty)


def required(now: float | None = None) -> str:
    wish = start_provider.read(paths.resolve(), time.time() if now is None else now)
    return wish.provider if wish.required and wish.all_projects else ""


def open_thread(thread: str) -> bool:
    columns = {_THREADS: {"thread_id": "TEXT", "payload_json": "TEXT"}}
    query = f"SELECT 1 FROM {_THREADS} WHERE thread_id = ? AND json_extract(payload_json, '$.settledOverride') IS NOT 'settled'"
    with t3_runs.table_reader(columns, {}, functions=("json_extract",)) as db:
        return db.execute(query, (thread,)).fetchone() is not None


_CURRENT_THREAD: Final = f"""
    SELECT k.value, {_json("t", "modelSelection")}, {_json("t", "settledOverride")}, r.status,
           EXISTS (SELECT 1 FROM {_RUNS} q INDEXED BY {_RUNS}_thread_status_idx WHERE q.thread_id = k.value AND q.status = 'queued')
      FROM json_each(?) k CROSS JOIN {_THREADS} t ON t.thread_id = k.value
      LEFT JOIN {_RUNS} r ON r.run_id = (
          SELECT x.run_id FROM {_RUNS} x INDEXED BY {_RUNS}_thread_ordinal_idx
           WHERE x.thread_id = k.value AND {threads.began("x")} ORDER BY x.ordinal DESC LIMIT 1)
     WHERE {_json("t", "archivedAt")} IS NULL AND {_json("t", "deletedAt")} IS NULL
       AND {_json("t", "modelSelection.instanceId")} = {_json("t", "providerInstanceId")}
       AND coalesce({_json("t", "handoff.state")}, '') NOT IN ('pending', 'departing', 'departed')
       AND {_json("t", "limitRecovery.autoResume")} IS NOT 0
"""
_PREPARED: Final = f"""\
       AND (?2 = 0 OR (r.status = 'interrupted' AND {_json("r", "startedAt")} IS NULL
            AND {_json("r", "modelSelection.instanceId")} = {_json("t", "providerInstanceId")}
            AND {_json("r", "modelSelection.model")} = {_json("t", "modelSelection.model")}
            AND NOT EXISTS (SELECT 1 FROM {_RUNS} x INDEXED BY {_RUNS}_thread_ordinal_idx WHERE x.thread_id = k.value AND x.run_id <> r.run_id)
            AND NOT EXISTS (SELECT 1 FROM {_ITEMS} i INDEXED BY {_ITEMS}_run_ordinal_idx WHERE i.run_id = r.run_id AND i.type = 'run_interrupt_request')))
"""
_NOT_PENDING: Final = f"""\
       AND NOT EXISTS (SELECT 1 FROM {_REQUESTS} q INDEXED BY {_REQUESTS}_thread_status_idx WHERE q.thread_id = k.value AND q.status = 'pending')
       AND NOT EXISTS (SELECT 1 FROM {_RUNS} q INDEXED BY {_RUNS}_thread_status_idx
                        WHERE q.thread_id = k.value AND q.status = 'queued' AND {_json("q", "queueHeld")} = 1 AND (
                          {_json("r", "manualContinuationOfRunId")} IS NULL OR {_json("r", "manualContinuationOfRunId")} NOT IN (SELECT value FROM json_each(?3))
                          OR {_json("r", "userMessageId")} IS NOT 'harness:resume:' || {_json("r", "manualContinuationOfRunId")} || ':message'
                          OR q.requested_at >= r.requested_at OR (?4 AND {_json("q", "modelSelection.instanceId")} IS NOT {_json("t", "providerInstanceId")})))
"""
_CURRENT: Final = _CURRENT_THREAD + _PREPARED + _NOT_PENDING
_REVIEW_CURRENT: Final = _CURRENT_THREAD + _NOT_PENDING


def selections(
    names: Collection[str],
    *,
    auto_settled: bool = False,
    completed: bool = False,
    prepared: bool = False,
    paused: Collection[str] = (),
    releasing: bool = False,
    review_return: bool = False,
) -> dict[str, dict[str, Any]]:
    if not names or review_return and (not completed or auto_settled or prepared):
        return {}
    try:
        with _selection_reader(review_return) as db:
            query = _REVIEW_CURRENT if review_return else _CURRENT
            rows = db.execute(query, (json.dumps([*names]), prepared, json.dumps([*paused]), releasing)).fetchall()
        shut = {name for name, _, settled, _, _ in rows if settled == "settled"}
        now = time.time()
        skip = threads.moving() | {name for name, rest in threads.rests(names).items() if rest.at or rest.until > now}
        if prepared:
            skip.update(_never(names))
        skip.update(masked([name for name, _, _, status, _ in rows if status == "completed"], now))
        only, free = required(), room(refresh=False, review_return=review_return)
        if shut and auto_settled:
            from harness_core import packet

            automatic = {one.id for one in threads.put_to_rest(shut) if one.state == "completed" and not one.moving}
            with suppress(OSError, sqlite3.Error, HarnessError):
                sizes = packet.settled(automatic)
                shut -= {name for name in automatic if sizes.get(name) is not None}
        skip.update(shut)
        found: dict[str, dict[str, Any]] = {}
        for name, raw, settled, status, queued in rows:
            if name in skip or not prepared and status not in (None, "starting", "running", "completed"):
                continue
            if (completed or settled == "settled") and (status != "completed" or queued):
                continue
            model = json.loads(raw)
            if (not only or only == model["instanceId"]) and free.has(_way(model, model["instanceId"]), review_return=review_return):
                found[name] = model
        return found
    except ODD:
        return {}


def step(
    stop: Stop,
    before: Collection[tuple[str, float]],
    now: float,
    has: Callable[[Way], bool],
    others: Callable[[Stop], Sequence[Way]],
    looks: Callable[[Stop], tuple[bool, str]],
    only: str | None = None,
) -> Step:
    if stop.alone:
        return Step(ALONE)
    moved = stop.now.instance != stop.by
    ways = [*([stop.now] if moved else []), *others(stop)]
    own = next((way for way in ways if way.instance == stop.by), None) if moved else stop.now
    only = required(now) if only is None else only
    if stop.research:
        if only and only != stop.research.provider:
            return Step(WAITS, why="the required provider has changed since this research began")
        only = stop.research.provider
    if only:
        ways = [way for way in ways if way.instance == only]
        if own and own.instance != only:
            own = None
        if moved and stop.now.instance != only:
            return Step(ALONE)
        if stop.stays in (_NAMED, _UNREAD_RULE) and (stop.by != only or stop.now.instance != only):
            return Step(WAITS, 0, stop.stays)
        if not any(has(way) for way in (ways + ([own] if own else []))):
            return Step(WAITS, 0, f"only {NAMES.get(only, only)} may go on and it has no room")
    if stop.pending and stop.stays:
        return Step(WAITS, why=stop.stays)
    if stop.stays == _NAMED and not (own and has(own)):
        return Step(WAITS, 0, _as_said(stop, _NAMED))
    if now < stop.first + WAIT_S:
        return Step(SOON, stop.first + LATE_S)
    if not stop.pending and (not only or stop.by == only) and stop.resets and -T3_S < stop.resets - now < NEAR_S:
        return Step(SOON, stop.resets + T3_S + EACH_S)
    waits = Step(WAITS, 0 if not stop.resets or stop.resets - stop.first > SOON_S else stop.resets + T3_S + EACH_S)
    if sum(at > max(stop.well, stop.worded) for _, at in before) >= TIMES:
        return waits._replace(until=0, why=_as_said(stop, "it has stopped again after each of three starts, so you decide how it goes on"))
    lately = {instance for instance, at in before if at > max(now - AGAIN_S, stop.worded)}
    free = [way for way in ways if way.instance not in {stop.by, *lately, *stop.filtered} and has(way)]
    back = Step(SENT, stop.first + LATE_S, way=own) if own and own.instance not in lately and has(own) else None
    if stop.pending == "starting" and back:
        return Step(ALONE)
    if back and not moved:
        return back
    what = _elsewhere(stop, now, free, lately, waits, looks)
    return back if back and not what.way else what


def _as_said(stop: Stop, why: str, cannot: str = "") -> str:
    if not stop.word:
        return why
    said_ = f"{SAID}{NAMES.get(stop.word, stop.word)}, "
    return f"{said_}{cannot}, and {why}" if cannot else f"{said_}but {why}"


def _elsewhere(
    stop: Stop,
    now: float,
    free: list[Way],
    lately: Collection[str],
    waits: Step,
    looks: Callable[[Stop], tuple[bool, str]],
) -> Step:
    never_, cannot = stop.stays in (_NAMED, _UNREAD_RULE), ""

    def stays(why: str) -> Step:
        return waits._replace(why=_as_said(stop, why, cannot))

    wanted = [way for way in free if way.instance == stop.word and not never_]
    if stop.word and not wanted and not never_:
        cannot = (
            "whose filter has stopped it before"
            if stop.word in stop.filtered
            else "with which it has stopped again"
            if stop.word in lately
            else "which has no room now"
        )
    elif wanted and stop.word == GEMINI and not looks(stop)[0]:
        wanted, cannot = [], "for which its conversation is too long"
        free = [way for way in free if way.instance != GEMINI]
    if wanted and stop.stays:
        stop, free = stop._replace(stays=""), wanted
    elif wanted:
        free.sort(key=lambda way: way.instance != stop.word)
    if stop.stays:
        return stays(stop.stays)
    kept = [way for way in free if way.instance in stop.kept and way.instance != stop.word]
    free = [way for way in free if way not in kept]
    if free and stop.busy:
        if 0 < stop.resets - now <= SOON_S:
            return stays("something of it still runs in the background, which another provider would end")
        if _finishes(stop, now):
            return Step(SOON, stop.first + LATE_S)
    if not free and not kept:
        out = " and ".join(NAMES.get(one, one) for one in stop.filtered if one != stop.by)
        its = f" (the filter of {out} has stopped it before)" if out else ""
        return stays(f"no other provider has room that may take it{its}")
    short, holds = looks(stop)
    if holds:
        return stays(_HOLDS.format(holds))
    if way := next((way for way in free if short or way.instance != GEMINI), None):
        return Step(SENT, stop.first + LATE_S, way=way)
    if may := [NAMES.get(way.instance, way.instance) for way in kept if short or way.instance != GEMINI]:
        return stays(KEPT.format(" and ".join(may)))
    return stays("only Gemini has room, and its conversation is too long for that")


def _finishes(stop: Stop, now: float) -> bool:
    return stop.behind == "fresh" and now < stop.stood + ENDS_S


def _rows(state: Path, run: str = "") -> list[sqlite3.Row]:
    with migration_view.opened(desk.store(state)) as db:
        there = "SELECT 1 FROM sqlite_master WHERE name = 'desk_limits'"
        if db is None or not db.execute(there).fetchone():
            return []
        db.row_factory = sqlite3.Row
        if run:
            return db.execute("SELECT * FROM desk_limits WHERE run = ?", (run,)).fetchall()
        return db.execute("SELECT * FROM desk_limits").fetchall()


def _note(state: Path, kept: Mapping[str, sqlite3.Row], found: Collection[tuple[Stop, Step]], now: float) -> bool:

    new = [
        (stop, step_, why)
        for stop, step_ in found
        for old in [kept.get(stop.run)]
        for why in [step_.why + (stop.receipt if stop.research or step_.how != ALONE or old and _verified(old) else "")]
        if old is None or old["how"] != SENT and (old["how"], old["until"], old["why"], old["stopped"]) != (step_.how, step_.until, why, stop.first)
    ]
    if new:
        with desk.writing(state, also=_DDL) as db:
            values = [(s.run, s.thread, s.first, s.by, s.resets, SOON if x.how == SENT else x.how, x.until, why) for s, x, why in new]
            db.execute(
                """INSERT INTO desk_limits(run,thread,stopped,by,resets,how,until,why)
                   SELECT value->>0,value->>1,value->>2,value->>3,value->>4,value->>5,value->>6,value->>7 FROM json_each(?) WHERE true
                   ON CONFLICT(run) DO UPDATE SET stopped=excluded.stopped,how=excluded.how,until=excluded.until,why=excluded.why WHERE how <> 'sent'""",
                (json.dumps(values),),
            )
            db.execute("DELETE FROM desk_limits WHERE stopped < ?1 AND at < ?1 AND how IN ('sent', 'over')", (now - KEPT_S,))
    return bool(new)


def _claims(state: Path, stop: Stop, way: Way, now: float) -> bool:
    with desk.writing(state, also=_DDL) as db:
        begun = db.execute("SELECT count(*) FROM desk_limits WHERE at > ? AND at <= ?", (now - MINUTE_S, now)).fetchone()[0]
        if begun >= MOST:
            return False
        took = db.execute(
            "UPDATE desk_limits SET goes = ?, at = ?, why = ? WHERE run = ? AND at < ? AND how = 'soon'",
            (way.instance, now, stop.receipt, stop.run, now - (MINUTE_S if stop.pending else RETRY_S)),
        )
        return took.rowcount == 1


SAID: Final = "its lead has said "
KEPT: Final = "only {} would have room, and this machine keeps that account for readers, so nobody else goes there by itself"
_WAS_KEPT: Final = re.compile(re.escape(KEPT).replace(r"\{\}", "([A-Z][a-z]+)(?: and .+)?"))


def words(stop: Stop, way: Way, ended: bool = False, waited: str = "") -> str:
    whose = NAMES.get(stop.by, stop.by)
    with_ = "It has room again, so you go on with it."
    if way.instance != stop.by:
        its = NAMES.get(way.instance, way.instance)
        with_ = f"Until then you worked with {whose}, and from now on you work with {its} ({way.model}), whatever your title says."
    said_ = "Go on exactly where you stopped."
    if stop.came:
        one = "One message has" if stop.came == 1 else f"{stop.came} messages have"
        said_ = (
            f"{one} come in since {desk.clock(stop.since)} that nobody has read, because each turn ended at once. Read all of that first, and "
            f'answer what asks something. `t3_thread_read(threadId="{stop.thread}", view="activity")` shows also what you can\'t see here. '
            "Then go on exactly where you stopped."
        )
    behind = (
        "What you still had running in the background was ended with the change of provider, so look first how it stands."
        if ended
        else "If something of yours was running in the background, look first how it stands."
    )
    if waited:
        behind += f" You have stood still until now, because {waited}.{' Your lead has let you go there.' if stop.word == way.instance else ''}"
    return f"{_OURS}{desk.clock(stop.first)}, because {whose}'s account had no room left. {with_} {said_} {behind}"


def _starts(
    state: Path,
    stop: Stop,
    way: Way,
    now: float,
    ours: Collection[str] = (),
    waited: str = "",
    only: str | None = None,
) -> bool:
    from harness_core import move_t3

    only = required() if only is None else only
    if stop.research and way.instance != stop.research.provider:
        return False
    if only != required() or only and way.instance != only or not _claims(state, stop, way, now):
        return False

    guarded = bool(only or stop.notice or stop.research)

    def may() -> str | bool:
        if stop.pending:
            from harness_core import places

            latest = places.local_limits(paths.resolve())
            if places.account(latest, way.instance, way.model, time.time(), ROOM) or _never([stop.thread]) or stop.thread in threads.moving():
                return ""
            _holds_none(state, stop, way)
            last = stops([stop.thread], [stop.run], starting=True).get(stop.thread)
            if not last or last.run != stop.run or last.alone or last.stays or last.behind or last.now != stop.now or required() != only:
                return ""
            if last.pending == "starting" and not places.exhausted(latest, stop.by, stop.now.model, time.time()):
                return ""
            if last.pending == "interrupted":
                _marks(state, stop, "pressed", now)
            return last.pending
        if guarded and (not room(refresh=False).has(way) or stop.thread in threads.moving()):
            return False
        if guarded and (rest := threads.rests([stop.thread]).get(stop.thread)) and (rest.at or rest.until > time.time()):
            return False
        if way.instance != stop.by or way.instance != stop.now.instance:
            if stop.thread in _never([stop.thread]):
                return False
            _holds_none(state, stop, way)
        claimed = _rows(state, stop.run) if stop.receipt else []
        if stop.receipt and (not claimed or (claimed[0]["how"], claimed[0]["at"], claimed[0]["goes"]) != (SOON, now, way.instance)):
            return False
        last = stops([stop.thread], ours, kept=claimed).get(stop.thread)
        return bool(
            last
            and (last.run, last.alone, last.now, last.begins, last.receipt) == (stop.run, "", stop.now, 0, stop.receipt)
            and (not guarded or not last.behind)
            and (not stop.receipt or way.instance not in last.filtered)
            and only == required()
        )

    try:
        if guarded or stop.pending:
            options = [{"id": key, "value": value} for key, _, value in (one.partition("=") for one in way.options)]
            model = {"instanceId": way.instance, "model": way.model, "options": options}
            if not move_t3.resume(stop.thread, stop.run, model, words(stop, way) if stop.notice else "", may, _PAUSE if stop.pending else ""):
                raise _Later
        else:
            if not may():
                raise _Later
            _send(state, stop, way, ours, waited)
    except _Later as later:
        _undone(state, stop, now if stop.pending else 0.0, str(later))
        return False
    except move_t3.Changed, move_t3.Refused, move_t3.Lost:
        _undone(state, stop, now)
        return False
    with desk.writing(state, also=_DDL) as db:
        receipt = stop.research.receipt() if stop.research else ""
        db.execute("UPDATE desk_limits SET how = 'sent', goes = ?, at = ?, why = ? WHERE run = ?", (way.instance, now, receipt, stop.run))
    return True


def _send(state: Path, stop: Stop, way: Way, ours: Collection[str], waited: str) -> None:
    from harness_core import move_t3

    ended = way != stop.now and _changes(state, stop, way)
    if ended and ((after := stops([stop.thread], [stop.run]).get(stop.thread)) is None or after.run != stop.run or after.begins):
        raise _Later
    if way.instance != stop.by:
        _holds_none(state, stop, way)
        _along(state)
    _holds_none(state, stop, way)
    if way != stop.now or way.instance != stop.by:
        since = datetime.fromtimestamp(time.time() - BEGINS_S, UTC).isoformat()
        try:
            with t3_runs.table_reader(_COLUMNS, _INDEXES, functions=_FUNCTIONS) as db:
                if not db.execute(_STILL_LAST, (stop.run, ended or stop.run in ours, since)).fetchone():
                    raise _Later
        except (OSError, sqlite3.Error, HarnessError) as exc:
            raise _Later(f"the last check could not read T3 ({type(exc).__name__})") from exc
    if required():
        raise _Later
    move_t3.t3("thread", "send", stop.thread, "-", text=words(stop, way, ended, waited), seconds=ANSWER_S)


class _Later(Exception):
    pass


def _holds_none(state: Path, stop: Stop, way: Way) -> None:
    if way.instance != stop.by and _searches(state, stop)[1]:
        raise _Later


def _changes(state: Path, stop: Stop, way: Way) -> bool:
    from harness_core import move_t3

    options = [part for one in way.options for part in ("--option", one)]

    def change() -> None:
        _holds_none(state, stop, way)
        if required():
            raise _Later
        move_t3.t3("thread", "configure", stop.thread, "--provider", way.instance, "--model", way.model, *options, seconds=ANSWER_S)

    try:
        change()
        return False
    except move_t3.Busy:
        now = time.time()
        _marks(state, stop, "busy", now)
        if 0 < stop.resets - now <= SOON_S or _finishes(stop, now):
            raise _Later from None
    _marks(state, stop, "pressed", now)

    def still() -> bool:
        if required():
            raise _Later
        return True

    move_t3.order(stop.thread, "thread.stop", still)
    until = time.monotonic() + STOPS_S
    while True:
        try:
            change()
            return True
        except move_t3.Busy:
            if time.monotonic() > until:
                raise
        time.sleep(1)


def _marks(state: Path, stop: Stop, what: Literal["busy", "pressed"], at: float) -> None:
    with desk.writing(state, also=_DDL) as db:
        db.execute(f"UPDATE desk_limits SET {what} = ? WHERE run = ?", (at, stop.run))


def _along(state: Path) -> set[str]:
    from harness_core import move_t3

    only = required()
    kept = _rows(state)
    paused = [row["run"] for row in kept if row["pressed"] and row["goes"] == only and row["how"] == SENT]
    left = set[tuple[str, str]]() if only else {(row["thread"], row["by"]) for row in kept if row["how"] in (SENT, OVER) or row["how"] == SOON and row["goes"]}
    if not left and not only:
        return set()

    def lie() -> dict[str, tuple[str, ...]]:
        with t3_runs.table_reader(_COLUMNS, _INDEXES, functions=_FUNCTIONS) as db:
            if not only:
                rows = db.execute(_LEFT, (json.dumps([json.dumps(one) for one in left]),)).fetchall()
                return {run: tuple(its) for run, *its in rows}
            rows = db.execute(_QUEUED, (only,)).fetchall()
        if not rows:
            return {}
        names = {row[2] for row in rows}
        ready = selections(names - _never(names).keys(), paused=paused)
        return {run: tuple(its) for run, *its in rows if its[1] in ready and ready[its[1]] == json.loads(its[0])}

    found = lie()
    waits = [move_t3.Queued(thread, run, text, json.loads(model)) for run, (model, thread, text, _) in found.items() if text and not secret(text)]

    checked: dict[str, tuple[str, ...]] | None = None

    def same(one: move_t3.Queued) -> bool:
        nonlocal checked
        if checked is None:
            checked = lie()
        return checked.get(one.run) == found[one.run] and only == required()

    if waits:
        with suppress(move_t3.Changed, move_t3.Refused, move_t3.Lost):
            move_t3.take_along(waits[:MOST] if only else waits, same)
        still = lie()
        return {one.thread for one in waits if one.run in still}
    return set()


def _lets_go(state: Path, but: Collection[str]) -> None:
    from harness_core import move_t3

    only = required()
    pressed = {row["run"]: row for row in _rows(state) if row["pressed"] and row["thread"] not in but and row["why"] not in _OLD_WAITS}
    if not pressed:
        return
    with t3_runs.table_reader(_COLUMNS, _INDEXES, functions=_FUNCTIONS) as db:
        rows = [(run, held) for run, goes, held in db.execute(_HELD, (json.dumps([*pressed]),)) if goes or pressed[run]["how"] == SENT]

    def release(run: str) -> bool:
        if not only:
            return not required()
        row = pressed[run]
        thread = row["thread"]
        if row["how"] != SENT or row["goes"] != only or _never([thread]):
            return False
        current = selections([thread], paused=[run], releasing=True)
        return thread in current and only == required()

    done: list[tuple[str]] = []
    for run, held in rows:
        with suppress(move_t3.Changed, move_t3.Refused, move_t3.Lost):
            if not held or move_t3.order(pressed[run]["thread"], "queue.resume", lambda run=run: release(run)):
                done.append((run,))
    if done:
        with desk.writing(state, also=_DDL) as db:
            db.executemany("UPDATE desk_limits SET pressed = 0 WHERE run = ?", done)


def _undone(state: Path, stop: Stop, at: float, why: str = "") -> None:
    with desk.writing(state, also=_DDL) as db:
        db.execute(
            "UPDATE desk_limits SET how = 'soon', at = ?1, goes = CASE WHEN ?1 > 0 THEN goes ELSE '' END, why = ?2 WHERE run = ?3 AND how <> 'sent'",
            (at, why + stop.receipt, stop.run),
        )


def _settles(state: Path, kept: Collection[sqlite3.Row], stand: Collection[str]) -> bool:
    gone = {row["run"]: row for row in kept if row["how"] in OPEN and row["run"] not in stand}
    if not gone:
        return False
    with t3_runs.table_reader(_COLUMNS, _INDEXES, functions=_FUNCTIONS) as db:
        after = {run: (*json.loads(said or "[null, null]"), accepted) for run, said, accepted in db.execute(_AFTER, (json.dumps([*gone]),))}
    rows: list[tuple[str, str, float, str, float, str]] = []
    only = required()
    for run, row in gone.items():
        message, began, accepted = after.get(run, (None, None, False))
        at = _seconds(began)
        if row["at"] and (accepted or not only and not _verified(row) and at >= int(row["at"])):
            how, goes, when = SENT, row["goes"], row["at"]
        elif row["until"] and str(message or "").startswith(_BY_T3):
            how, goes, when = SENT, row["by"], at
        else:
            how, goes, when = OVER, "", 0.0
        receipt = order.receipt() if accepted and (order := research_return.saved(row["why"])) else ""
        rows.append((how, goes, when, run, row["at"], receipt))
    with desk.writing(state, also=_DDL) as db:
        db.execute(
            """UPDATE desk_limits SET how = value->>0, goes = value->>1, at = value->>2, why = value->>5
               FROM json_each(?) WHERE run = value->>3 AND how <> 'sent' AND at = value->>4""",
            (json.dumps(rows),),
        )
    return True


def look(state: Path, world: World, now: float) -> float:
    only = required(now)
    names = {ask.sender[1] for ask in world.asks if ask.kind == desk.LIMIT and ask.sender[0] == world.here}
    kept = _rows(state)
    verified = {row["run"]: row for row in kept if _verified(row)}
    waiting = {row["thread"] for row in verified.values() if row["how"] in OPEN} - names
    names |= {row["thread"] for row in kept if row["how"] in OPEN}
    names.update(name for (machine, name), status in world.states.items() if machine == world.here and status == "starting")
    recent = {row["thread"] for row in kept if row["how"] == OVER and (only and row["stopped"] > now - SOON_S or _verified(row))}
    names.update(masked(recent - names, now, kept, recorded=True))
    ours = {row["run"] for row in kept if row["pressed"] > now - SAID_S or row["how"] in OPEN and row["goes"]}
    began = time.monotonic()
    found = {id_: stop for id_, stop in stops(names, ours, starting=True, kept=kept).items() if stop.alone != CLOSED} if names else {}
    found = {
        name: stop
        for name, stop in found.items()
        if world.now((world.here, name)) == (world.here, name)
        and (name not in waiting or stop.run in verified and (stop.receipt or verified[stop.run]["why"] in _OLD_WAITS))
    }
    if any(stop.pending == "starting" for stop in found.values()):
        from harness_core import places

        said_ = places.local_limits(paths.resolve())
        found = {k: s for k, s in found.items() if s.pending != "starting" or places.exhausted(said_, s.by, s.now.model, now)}
    news = _settles(state, kept, {stop.run for stop in found.values()})
    left = _along(state)
    if ours:
        _lets_go(state, left)
    if not names:
        return now + EACH_S if ours or left else 0.0
    of = {row["run"]: row for row in kept}
    readers = _readers(state, world, now) if any(not s.pending for s in found.values()) else set[str]()
    named = _never(found) if found else {}
    words_ = {
        ask.sender[1]: desk.word(world, ask, found[ask.sender[1]].stood)
        for ask in world.asks
        if ask.kind == desk.LIMIT and ask.sender[0] == world.here and ask.sender[1] in found
    }
    leading = {world.now(lead) for lead in world.led.values()}
    only_readers = reserved_for_readers() if found else ()

    def turn(stop: Stop) -> tuple[int, float]:
        first = 0 if (world.here, stop.thread) in leading else 1 if "release" in stop.title.lower() else 2
        return first, stop.first

    has: Room | None = None
    history: dict[str, list[sqlite3.Row]] = defaultdict(list)
    for row in kept:
        if row["at"]:
            history[row["thread"]].append(row)
    starts = 0
    todo: list[tuple[Stop, Step]] = []
    for stop in sorted((stop for stop in found.values() if not stop.begins), key=turn):
        who = world.here, stop.thread
        old = of.get(stop.run)
        if stop.pending:
            if stop.alone or stop.behind or who in world.moving:
                continue
            if stop.pending == "starting" and now - stop.at > SOON_S and (not old or old["how"] == OVER or old["why"] == _OLD):
                todo.append((stop, Step(WAITS, why=_OLD)))
                continue
            if now < stop.first + WAIT_S or starts >= MOST:
                todo.append((stop, Step(SOON)))
                continue
        elif who_hears.not_known(world, who):
            stop = stop._replace(stays=stop.stays or "nobody knows who began it")
        elif not who_hears.leads(world, who):
            stop = stop._replace(alone="a person has begun it")
        elif stop.thread in readers:
            stop = stop._replace(alone="the harness has started it as a reader")
        if has is None:
            has, began = room(), time.monotonic()
        busy = bool(old and old["busy"] and stop.behind)
        word, worded = words_.get(stop.thread, ("", 0.0))
        stop = stop._replace(busy=busy, stays=named.get(stop.thread) or stop.stays, word=word, worded=worded, kept=() if reads(stop.title) else only_readers)
        before = [(row["goes"], row["at"]) for row in history[stop.thread] if row["run"] != stop.run]
        what = step(stop, before, now, has.has, has.others, lambda one: _looks(state, of.get(one.run), one), only)
        starts += int(what.way is not None)
        if what.way and old and (kept_ := _WAS_KEPT.search(old["why"])):
            what = what._replace(why=kept_[0])
        todo.append((stop, what))
    news |= _note(state, of, todo, now)
    for stop, what in todo:
        if what.way and time.monotonic() - began < LONG_S:
            news |= _starts(state, stop, what.way, now, ours, what.why, only)
    if news:
        left = _along(state)
        _lets_go(state, left)
        desk.spread(state, now)
    todo = [(stop, what) for stop, what in todo if what.how != ALONE]
    due = [stop.begins + BEGINS_S for stop in found.values() if stop.begins]
    if not todo:
        due += [now + EACH_S] if left or ours else []
        return min(due) if due else 0.0
    due += [stop.first + WAIT_S for stop, _ in todo if stop.first + WAIT_S > now]
    due += [now + MINUTE_S] if any(what.way or stop.busy and what.how == SOON for stop, what in todo) else []
    return min((*due, now + EACH_S))


@cache
def _rule() -> str:
    return hashlib.sha256(Path(__file__).read_bytes() + credential_text.VERSION.encode()).hexdigest()[:12]


def _looks(state: Path, row: sqlite3.Row | None, stop: Stop) -> tuple[bool, str]:
    rule = _rule()
    if row and (row["secret"] or "").startswith(f"{rule} "):
        _, short, holds = row["secret"].split(" ", 2)
        return short == "short", holds or waits_with(stop.thread)
    return _searches(state, stop)


def _searches(state: Path, stop: Stop) -> tuple[bool, str]:
    rule = _rule()
    is_short, holds = conversation(stop.thread)
    with desk.writing(state, also=_DDL) as db:
        db.execute("UPDATE desk_limits SET secret = ? WHERE run = ?", (f"{rule} {'short' if is_short else 'long'} {holds}", stop.run))
    return is_short, holds or waits_with(stop.thread)


def _readers(state: Path, world: World, now: float) -> set[str]:
    from harness_core import readings

    its = readings.known(state, world, now)
    return {id_ for machine, id_ in (world.now(one.reader) for one in its.readings) if machine == world.here}


def closes(state: Path, world: World, now: float) -> None:
    from harness_core import move_t3, readings

    orders = {id_: order for (machine, id_), order in readings.known(state, world, now).taken_over().items() if machine == world.here}
    if not orders or required():
        return
    for stop in stops(orders).values():
        if stop.alone or stop.begins or orders[stop.thread] not in _order(stop):
            continue
        with suppress(move_t3.Changed, move_t3.Refused, move_t3.Lost):
            move_t3.order(stop.thread, "thread.stop")
            move_t3.t3("thread", "settle", stop.thread, seconds=ANSWER_S)


def _order(stop: Stop) -> str:
    with t3_runs.table_reader(_COLUMNS, _INDEXES, functions=_FUNCTIONS) as db:
        row = db.execute(_ORDER, (stop.run,)).fetchone()
    return str(row[0] or "") if row else ""


class Said(NamedTuple):
    until: float
    why: str
    goes: bool
    answers: str = ""
    research: bool = False


def said(state: Path) -> dict[str, Said]:
    return {
        row["run"]: Said(row["until"], why, row["how"] != ALONE, why if why.startswith(SAID) else "", bool(research_return.saved(row["why"])))
        for row in _rows(state)
        if row["how"] != OVER
        for why in [row["why"].partition("\t")[0]]
    }


def all_the_same(text: str, *ids: str) -> str:
    kept = _WAS_KEPT.search(text)
    return f" If it is to go there all the same: `harness desk let-go-on {' '.join(ids)} --with {kept[1].lower()}`." if kept else ""


def older(*threads: Address) -> str:
    which = " and ".join(f'threadId="{id_}", environmentId="{machine}"' for machine, id_ in threads)
    whose = "its machine has" if len(threads) == 1 else "their machine has"
    return f"{whose} an older harness, so do it yourself with `t3_thread_configure` (another provider) and then `t3_thread_send`, for {which}"


def blocked(state: Path, names: Collection[str]) -> list[sqlite3.Row]:
    return [row for row in _rows(state) if row["how"] == WAITS and row["thread"] in names] if names else []


def gone_on(state: Path, now: float) -> list[tuple[str, float, str, float, str]]:
    rows = [row for row in _rows(state) if row["how"] == SENT and row["at"] > now - SAID_S]
    last = {row["thread"]: row for row in sorted(rows, key=lambda row: row["at"])}
    callers = research_return.completed(last.values())
    return [(id_, row["stopped"], NAMES.get(row["goes"], str(row["goes"])), row["at"], callers.get(row["run"], "")) for id_, row in last.items()]


def resumes() -> bool | None:
    with suppress(OSError, ValueError, AttributeError):
        said_ = json.loads((paths.t3_home() / "userdata/settings.json").read_text())
        return said_.get("autoResumeLimitedThreads") is True
    return None


ODD: Final = (OSError, ValueError, LookupError, TypeError, AttributeError, sqlite3.Error, HarnessError)
