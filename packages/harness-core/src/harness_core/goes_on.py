"""A thread that has stopped because its account is empty goes on, with whichever provider has room for it.

`stopped` sees who has stopped and calls this on the thread's own machine. Each stop is decided for itself, and goes on once:
with its own provider if that has room again, or else with another one that may take it. If none has room it waits, and T3
starts it again when the account has room (`autoResumeLimitedThreads`). Whoever waits for it hears that once, on their desk.

T3 is asked right before whether that stop is still the last thing that has happened. Two that look at the same moment are
kept apart by the store. Nothing here touches an account or a sign-in: it only names another provider and sends a message."""

import hashlib
import json
import platform
import re
import sqlite3
import time
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import suppress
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
"""So long after a stop somebody else may come first: a lead, a new sign-in, or T3 with a new number of what is used."""
NEAR_S: Final = 1200
"""A thread whose account has room again so soon is left to T3."""
T3_S: Final = 600
"""So long after that moment T3 may take to start it."""
SOON_S: Final = 3600
"""Whoever waits for a thread hears at once that it waits for longer than this."""
LATE_S: Final = 1200
"""If a stop has not been settled after so long, its lead hears of it as of any other."""
EACH_S: Final = 300
"""So often it is looked again whether there is room for one that waits."""
RETRY_S: Final = 180
"""So long T3 may take until a message shows. If the thread still stands there then, it is sent once more."""
MINUTE_S: Final = 60
BEGINS_S: Final = 60
"""So long a message that has just come may still begin a turn by itself."""
MOST: Final = 5
"""So many begin on one machine in the same minute, so that forty at once empty neither the next account nor the machine."""
AGAIN_S: Final = 3600
"""So often at most a thread goes on with the same provider."""
TIMES: Final = 3
"""If it has stopped again so often without a turn that ended well, its lead decides."""
ROOM: Final = 80
"""A provider has room if less than this is used, in percent, in every window that counts for the model."""
FEW: Final = 60
LETTERS: Final = 200_000
"""Only a thread with fewer messages and letters goes to Gemini. Long work goes badly there."""
KEPT_S: Final = 14 * 86_400
SAID_S: Final = 86_400
"""So long it can be read that a thread has gone on."""
LONG_S: Final = 20
"""If T3 is slow, no more are started in one go after so long. The others come at the next look."""
ANSWER_S: Final = 30
ENDS_S: Final = 600
"""So long after it has stopped a thread may finish what it has begun last in the background, before another provider ends it."""
STOPS_S: Final = 10
"""So long T3 may take after a Stop until it lets a thread change its provider. It took a second."""

SOON, WAITS, ALONE, SENT, OVER = "soon", "waits", "alone", "sent", "over"  # fmt: skip
"""It will be settled soon. It waits for its account. Nobody but a person or T3 lets it go on. It has been started. It has gone on
in another way."""
NAMES: Final = {"claudeAgent": "Claude", "codex": "Codex", "antigravity": "Gemini"}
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
"""One row for each turn that an empty account has ended. `until` is until when nobody need hear of it, `goes` with which provider
the thread was started again, and `at` when that was tried last. Behind `why` stand the ways of a reader, each after a tab. `secret` is by which rule it was looked at, whether it is short, and what its conversation holds.
`busy` is when T3 has refused another provider because something still ran in the background, and `pressed` when Stop was pressed for
that, until the messages that it holds back are let go."""

_PROJECTS: Final = "projection_projects"
_THREADS: Final = "orchestration_v2_projection_threads"
_RUNS: Final = "orchestration_v2_projection_runs"
_ITEMS: Final = "orchestration_v2_projection_turn_items"
_REQUESTS: Final = "orchestration_v2_projection_runtime_requests"
_MESSAGES: Final = "orchestration_v2_projection_messages"
_SESSIONS: Final = "orchestration_v2_projection_provider_threads"
_COLUMNS: Final[dict[str, Mapping[str, str]]] = {
    _THREADS: dict.fromkeys(
        ("thread_id", "project_id", "title", "payload_json"), "TEXT"
    ),
    _PROJECTS: dict.fromkeys(("project_id", "workspace_root"), "TEXT"),
    _RUNS: {
        **dict.fromkeys(("run_id", "thread_id", "status", "requested_at"), "TEXT"),
        **{"completed_at": "TEXT", "payload_json": "TEXT", "ordinal": "INTEGER"},
    },
    _ITEMS: {
        **dict.fromkeys(
            ("turn_item_id", "run_id", "thread_id", "type", "status"), "TEXT"
        ),
        **{"payload_json": "TEXT", "ordinal": "INTEGER"},
    },
    _REQUESTS: dict.fromkeys(("thread_id", "status"), "TEXT"),
    _MESSAGES: dict.fromkeys(("message_id", "payload_json"), "TEXT"),
    _SESSIONS: dict.fromkeys(("thread_id", "payload_json"), "TEXT"),
}
_INDEXES: Final = {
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
# In these a model has done something, so it has read what began the turn. That an account is empty comes as an answer too.
_DID: Final = ", ".join(f"'{one}'" for one in t3_runs.WORK if one not in ("assistant_message", "compaction"))  # fmt: skip


def did_work(run_id: str) -> str:
    """An indexed check for the first sign of work, even in a turn that failed."""
    return f"EXISTS (SELECT 1 FROM {_ITEMS} w INDEXED BY {_ITEMS}_run_ordinal_idx WHERE w.run_id = {run_id} AND w.type IN ({_DID}))"


def _works(run: str) -> str:
    """Also one that has ended well and only said something."""
    return f"({run}.status = 'completed' OR {did_work(f'{run}.run_id')})"


# Each message since a turn ended well last whose own turn has ended at the limit before anybody has read it. A thread that has
# gone on after a message of ours has heard of those before it.
_UNREAD: Final = f"""
    SELECT json_array(count(*), min(x.requested_at)) FROM {_RUNS} x INDEXED BY {_RUNS}_thread_ordinal_idx
      LEFT JOIN {_MESSAGES} m ON m.message_id = {_json("x", "userMessageId")}
     WHERE x.thread_id = t.thread_id AND x.status = 'failed' AND x.ordinal <= r.ordinal AND x.ordinal > coalesce((
           SELECT max(y.ordinal) FROM {_RUNS} y INDEXED BY {_RUNS}_thread_ordinal_idx WHERE y.thread_id = t.thread_id
              AND CASE y.status WHEN 'completed' THEN 1 WHEN 'failed' THEN {_works("y")} AND EXISTS (
                  SELECT 1 FROM {_MESSAGES} n WHERE n.message_id = {_json("y", "userMessageId")}
                     AND substr({_json("n", "text")}, 1, {len(_OURS)}) = '{_OURS}') END), -1)
       AND substr(coalesce({_json("x", "userMessageId")}, ''), 1, {len(_BY_T3)}) <> '{_BY_T3}'
       AND substr(coalesce({_json("m", "text")}, ''), 1, {len(_OURS)}) <> '{_OURS}'
       AND EXISTS (SELECT 1 FROM {_ITEMS} e INDEXED BY {_ITEMS}_run_ordinal_idx
                    WHERE e.run_id = x.run_id AND e.type = 'error' AND {_json("e", "failure.class")} = 'usage_limit')
       AND NOT {_works("x")}
"""
# The last turn in which a model has done something, and when the first one after it, or it itself, has ended at the limit. What
# still runs in the background as far as T3 knows, each with its turn: Claude names it, and of the others the item is open.
_LAST: Final = f"""
    SELECT y.ordinal FROM {_RUNS} y INDEXED BY {_RUNS}_thread_ordinal_idx
     WHERE y.thread_id = t.thread_id AND {_works("y")} ORDER BY y.ordinal DESC LIMIT 1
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
# The last turn that has begun, and what has come after it. A message that waits in the queue is no sign that somebody has let the
# thread go on: T3 begins only what comes to a thread that rests, and then at once.
_STOPS: Final = f"""
    SELECT t.thread_id, t.title,
           {_json("t", "providerInstanceId", "modelSelection", "archivedAt", "deletedAt", "settledOverride", "snoozedUntil", "handoff.state", "limitRecovery.runId", "limitRecovery.autoResume", "limitRecovery.snooze")},
           r.run_id, r.status, r.completed_at, {_json("r", "providerInstanceId")},
           (SELECT {_json("i", "failure.class", "failure.resetAt")} FROM {_ITEMS} i INDEXED BY {_ITEMS}_run_ordinal_idx
             WHERE i.run_id = r.run_id AND i.type = 'error' ORDER BY i.ordinal DESC LIMIT 1),
           (SELECT max(x.requested_at) FROM {_RUNS} x INDEXED BY {_RUNS}_thread_ordinal_idx WHERE x.thread_id = t.thread_id
               AND x.ordinal > r.ordinal AND x.status = 'queued' AND {_json("x", "queueHeld")} IS NOT 1 AND x.requested_at > r.completed_at),
           EXISTS (SELECT 1 FROM {_RUNS} x INDEXED BY {_RUNS}_thread_ordinal_idx WHERE x.thread_id = t.thread_id
                      AND x.ordinal > r.ordinal AND x.status = 'queued' AND {_json("x", "queueHeld")} = 1),
           EXISTS (SELECT 1 FROM {_REQUESTS} q INDEXED BY {_REQUESTS}_thread_status_idx
                    WHERE q.thread_id = t.thread_id AND q.status = 'pending'),
           (SELECT json_group_array(DISTINCT {_json("f", "providerInstanceId")})
              FROM {_ITEMS} e INDEXED BY {_ITEMS}_thread_type_idx CROSS JOIN {_RUNS} f ON f.run_id = e.run_id
             WHERE e.thread_id = t.thread_id AND e.type = 'error' AND {_json("e", "failure.code")} IN ({_FILTERS})),
           (SELECT x.completed_at FROM {_RUNS} x INDEXED BY {_RUNS}_thread_ordinal_idx
             WHERE x.thread_id = t.thread_id AND x.status = 'completed' ORDER BY x.ordinal DESC LIMIT 1),
           ({_UNREAD}), {_BEHIND}
      FROM json_each(?) k CROSS JOIN {_THREADS} t ON t.thread_id = k.value
      CROSS JOIN {_RUNS} r INDEXED BY {_RUNS}_thread_ordinal_idx ON r.thread_id = t.thread_id AND r.ordinal = (
           SELECT x.ordinal FROM {_RUNS} x INDEXED BY {_RUNS}_thread_ordinal_idx
            WHERE x.thread_id = t.thread_id AND {threads.began("x")} ORDER BY x.ordinal DESC LIMIT 1)
"""
# What nobody has read of a thread that stands still: what waits in its queue, and what has begun a turn that ended at once. And
# whether its user has typed it.
_LIES: Final = f"""
    SELECT k.value, r.requested_at, {TYPED}, {_json("m", "text")}
      FROM json_each(?) k CROSS JOIN {_RUNS} r INDEXED BY {_RUNS}_thread_status_idx
        ON r.thread_id = k.value AND r.status IN ('queued', 'failed')
      CROSS JOIN {_MESSAGES} m ON m.message_id = {_json("r", "userMessageId")}
     WHERE r.status = 'queued' OR r.ordinal > coalesce((
           SELECT y.ordinal FROM {_RUNS} y INDEXED BY {_RUNS}_thread_ordinal_idx
            WHERE y.thread_id = k.value AND {_works("y")} ORDER BY y.ordinal DESC LIMIT 1), -1)
     ORDER BY r.requested_at, r.ordinal
"""
# The message of a turn, if nothing came after it: neither another turn, whoever began it and whether it has begun, nor a message
# into this one. It does not matter when, and one that was taken back counts as well.
_ORDER: Final = f"""
    SELECT {_json("m", "text")} FROM {_RUNS} r CROSS JOIN {_MESSAGES} m ON m.message_id = {_json("r", "userMessageId")}
     WHERE r.run_id = ?
       AND NOT EXISTS (SELECT 1 FROM {_RUNS} x INDEXED BY {_RUNS}_thread_ordinal_idx WHERE x.thread_id = r.thread_id AND x.ordinal > r.ordinal)
       AND (SELECT count(*) FROM {_ITEMS} i INDEXED BY {_ITEMS}_run_ordinal_idx WHERE i.run_id = r.run_id AND i.type = 'user_message') < 2
"""
_AS_IT_IS: Final = ", ".join((_json("t", "modelSelection"), "t.thread_id", _json("m", "text"), _json("r", "modelSelection")))  # fmt: skip
_STILL: Final = f"""
    SELECT {_AS_IT_IS} FROM {_RUNS} r CROSS JOIN {_THREADS} t ON t.thread_id = r.thread_id
      CROSS JOIN {_MESSAGES} m ON m.message_id = {_json("r", "userMessageId")}
     WHERE r.run_id = ? AND r.status = 'queued'
"""
# What still waits for the provider that a thread has left, and with what the thread works now. Its user may have named the other
# provider on purpose, but not in what they typed before the thread worked with the new one.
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
# The providers whose own filter has stopped one of these threads.
_FILTERED: Final = f"""
    SELECT DISTINCT {_json("f", "providerInstanceId")}
      FROM json_each(?) k CROSS JOIN {_ITEMS} e INDEXED BY {_ITEMS}_thread_type_idx CROSS JOIN {_RUNS} f ON f.run_id = e.run_id
     WHERE e.thread_id = k.value AND e.type = 'error' AND {_json("e", "failure.code")} IN ({_FILTERS})
"""
# When an account of each provider was empty last, whichever thread has found that. The index has only these errors.
_EMPTY: Final = f"""
    SELECT {_json("r", "providerInstanceId")} by, max(r.completed_at)
      FROM {_ITEMS} i INDEXED BY {_ITEMS}_usage_limit_idx CROSS JOIN {_RUNS} r ON r.run_id = i.run_id
     WHERE i.type = 'error' AND i.status = 'failed'
       AND CASE WHEN json_valid(i.payload_json) THEN json_extract(i.payload_json, '$.failure.class') = 'usage_limit' ELSE 0 END
     GROUP BY by
"""
# How a thread has gone on that nobody here has started: the first turn after the stop.
_AFTER: Final = f"""
    SELECT k.value, {_json("x", "userMessageId", "startedAt")}
      FROM json_each(?) k CROSS JOIN {_RUNS} r ON r.run_id = k.value
      CROSS JOIN {_RUNS} x INDEXED BY {_RUNS}_thread_ordinal_idx ON x.thread_id = r.thread_id AND x.ordinal = (
           SELECT y.ordinal FROM {_RUNS} y INDEXED BY {_RUNS}_thread_ordinal_idx
            WHERE y.thread_id = r.thread_id AND y.ordinal > r.ordinal AND {threads.began("y")} ORDER BY y.ordinal LIMIT 1)
"""
# After changing provider, check only this run and any newer turns, right before sending.
_STILL_LAST: Final = f"""
    SELECT 1 FROM {_RUNS} r WHERE r.run_id = ? AND (r.status = 'failed' OR ?) AND NOT EXISTS (
        SELECT 1 FROM {_RUNS} x INDEXED BY {_RUNS}_thread_ordinal_idx
         WHERE x.thread_id = r.thread_id AND x.ordinal > r.ordinal
           AND ({threads.began("x")} OR (x.status = 'queued' AND {_json("x", "queueHeld")} IS NOT 1
                AND x.requested_at > r.completed_at AND x.requested_at > ?)))
"""
# Whose thread goes on again, and whose messages a Stop still holds back. After a restart of T3 one can be older than the turn.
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
    """With what a thread goes on. `options` are T3's, each as it stands behind `--option`."""

    instance: str
    model: str
    options: tuple[str, ...] = ()


class Stop(NamedTuple):
    """The last turn of a thread, which an empty account has ended. All times are by the clock here."""

    thread: str
    run: str
    title: str
    # Whose account was empty, and what the thread is set to now.
    by: str
    now: Way
    effort: str
    at: float  # End of the newest failed turn, which is the one to recheck and start.
    resets: float
    # Why nobody lets it go on: it is somebody else's. Or why it stays with its own provider.
    alone: str = ""
    stays: str = ""
    # When a turn of it ended well last.
    well: float = 0
    # The providers whose own filter has stopped it before. It goes to none of them, and to every other one.
    filtered: tuple[str, ...] = ()
    # How many messages nobody has read since then, and when the first of them came.
    came: int = 0
    since: float = 0
    # T3 doesn't let it change its provider without a Stop.
    busy: bool = False
    # What T3 names in the background. It is fresh if it was begun in the last turn that has done something. What is older is
    # most often long gone, and only T3 still has a note of it. And since when the thread stands still.
    behind: Literal["", "old", "fresh"] = ""
    stood: float = 0
    # With which provider its lead has said that it goes on, and when.
    word: str = ""
    worded: float = 0
    # When a message has come that may still begin a turn by itself. Until then nobody does anything.
    begins: float = 0
    # The providers that this machine keeps for readers, if it is none. It goes to none of them by itself.
    kept: tuple[str, ...] = ()

    @property
    def first(self) -> float:
        """When it stopped doing work. Another failed delivery changes the run but starts no new wait."""
        return self.stood or self.at


class Step(NamedTuple):
    """What to do about a stop. `until` is until when nobody need hear of it."""

    how: str
    until: float = 0
    why: str = ""
    way: Way | None = None
    # With what whoever waits for it can let it go on, because only they know who wrote what it reads.
    ways: tuple[Way, ...] = ()


def _seconds(said: object) -> float:
    with suppress(TypeError, ValueError):
        return datetime.fromisoformat(str(said)).timestamp()
    return 0.0


# ---- Who stays with its own provider ------------------------------------------------------------------------------------

_READS: Final = re.compile(
    r"""^\W*(?:(?:outside|second|final|last|fresh|independent|cross-provider)\s+)*
        (?:review(?:er|s)?|readers?|reading|evaluation)\b(?!['’]s)
      | ^[^·]*\b(?:low|medium|high|xhigh|max)\s*·\s*(?:(?:second|outside)\s+)*
        (?:reads|readers?|reviews?|reviewer|challenges|judges|evaluates)\b
      | ·\s*(?:outside|independent)\s+reader\b(?!['’]s)
      | \b(?:another\s+provider\s+than|independent\s+review|recheck|second\s+eyes)\b""",
    re.IGNORECASE | re.VERBOSE,
)
"""How the title of a reader begins: "REVIEW K3 · …", "OUTSIDE READER 4 · …", "Neon xhigh · reads …"."""
_PINNED: Final = re.compile(
    r"\b(?:claude|opus|fable|sonnet|haiku|codex|astra|sol|gpt|gemini|neon)\b[^·();]{0,40}\bbecause\b",
    re.IGNORECASE,
)


_HOLDS: Final = "no other provider gets its conversation, because that holds something like a secret ({})"
_READER: Final = "it is a reader, which must not run on the provider of whoever wrote what it reads"  # fmt: skip


def reads(title: str) -> bool:
    """Whether a thread with this title only reads what others have written."""
    return bool(_READS.search(title))


SECTION: Final = "moves"
"""The table of a project's settings with the threads that never move: `stay = ["THREAD", …]`."""
_NAMED: Final = "its project has said that this thread never moves, because of what its history holds"
_UNREAD_RULE: Final = "the settings of its project can't be read, and they can say that it never moves"  # fmt: skip


def validate(raw: Mapping[str, Any]) -> tuple[str, ...]:
    """The ``[moves]`` table."""
    ids: object = raw.get("stay", [])
    names = cast(list[object], ids) if isinstance(ids, list) else [None]
    # One that is written wrong would move, and nobody would notice.
    if raw.keys() - {"stay"} or not all(isinstance(x, str) and neighbours.ADDRESS.fullmatch(x) for x in names):  # fmt: skip
        raise workspace_policy.invalid(".harness.toml", f"{SECTION}.stay", "expected_a_list_of_thread_ids")  # fmt: skip
    return tuple(map(str, names))


def never(thread: str, root: str) -> str:
    """Why this thread goes to no other provider and to no other machine, as the main folder of its project says. Empty if it may.
    What has gone somewhere can't be taken back from there, so it stays as well if that can't be read."""
    try:
        # Whatever is in doubt there counts as not read. A command that only shows something would go on without it.
        with workspace_policy.reader_scope():
            said_ = validate(workspace_policy.load_section(Path(root), SECTION)) if root else ()  # fmt: skip
    except OSError, ValueError, HarnessError:
        return _UNREAD_RULE
    return _NAMED if thread in said_ else ""


def _only_readers() -> tuple[str, ...]:
    """Whose accounts this machine keeps for readers. If its settings can't be read, nothing in them holds, and `harness doctor` says so."""
    try:
        said_ = host.settings(paths.resolve()).get(SECTION, {})
    except HarnessError:
        return ()
    of = {name.lower(): instance for instance, name in NAMES.items()}
    return tuple(of[name] for name in said_.get(host.ONLY_READERS_TO, ()))


def _never(names: Collection[str]) -> dict[str, str]:
    with t3_runs.table_reader(_COLUMNS, _INDEXES, functions=_FUNCTIONS) as db:
        roots = dict(db.execute(_ROOTS, (json.dumps([*names]),)).fetchall())
    # A few projects at most, and each is read once.
    with workspace_policy.command_scope():
        return {id_: why for id_, root in roots.items() if (why := never(id_, str(root or "")))}  # fmt: skip


def _stays(title: str) -> str:
    if reads(title):
        return _READER
    if _PINNED.search(title):
        return "its title says why it is with this provider"
    return ""


def stops(names: Collection[str], ours: Collection[str] = ()) -> dict[str, Stop]:
    """These threads of this machine, as far as an empty account has ended their last turn and nothing has happened since.
    `ours` are the turns after which the harness itself has pressed Stop."""
    with t3_runs.table_reader(_COLUMNS, _INDEXES, functions=_FUNCTIONS) as db:
        rows = db.execute(_STOPS, (json.dumps([*names]),)).fetchall()
    found: dict[str, Stop] = {}
    for id_, title, about, run, status, ended, by, failure, newer, held, asks, filtered, well, unread, behind in rows:  # fmt: skip
        on, model, archived, deleted, settled, snoozed, goes, of, resumes, rests = json.loads(about or "[]") or [None] * 10  # fmt: skip
        class_, again = json.loads(failure or "[null, null]")
        if status != "failed" and run not in ours or class_ != "usage_limit":
            continue
        now = _way(model, str(on))
        # T3 lets each of them go on by itself. If that is off for this very turn, somebody has pressed Stop.
        by_hand = run not in ours and (held or (of == run and resumes == 0 and not rests))  # fmt: skip
        alone = next(
            (
                why
                for is_, why in (
                    (archived or deleted or settled == "settled", CLOSED),
                    (_seconds(snoozed) > time.time(), "it is snoozed"),
                    (by_hand, "it was stopped by hand"),
                    (asks, "it waits for an answer"),
                    (goes in ("pending", "departing", "departed"), "it is moving"),
                )
                if is_
            ),
            "",
        )
        found[id_] = Stop(
            *(id_, run, str(title or ""), str(by), now, _effort(now)),
            *(_seconds(ended), _seconds(again), alone),
            *(_stays(str(title or "")), _seconds(well), tuple(json.loads(filtered))),
            *(count := json.loads(unread))[:1],
            since=_seconds(count[1]),
            begins=at if (at := _seconds(newer)) > time.time() - BEGINS_S else 0,
            **_behind(behind),
        )
    return found


def _behind(said_: str) -> dict[str, Any]:
    """What T3 knows of the background of a thread, as `Stop` has it."""
    last, stood, items, sessions = json.loads(said_)
    begun = {*items}
    for tasks in sessions:
        # What it has only planned for later has no turn, and T3 refuses nothing for that.
        begun |= {task["runId"] for task in tasks or () if task.get("runId")}
    return {
        "behind": "fresh" if last in begun else "old" if begun else "",
        "stood": _seconds(stood),
    }


def _way(said_: object, instance: str) -> Way:
    """T3's own form of what a thread runs with. Its options are a list, and were a table before."""
    model = cast(dict[str, Any], said_) if isinstance(said_, dict) else {}
    options: object = model.get("options")
    if isinstance(options, dict):
        pairs = [*cast(dict[str, Any], options).items()]
    else:
        rows = cast(list[dict[str, Any]], options if isinstance(options, list) else [])
        pairs = [(str(one["id"]), one["value"]) for one in rows]
    return Way(instance, str(model.get("model") or ""), tuple(f"{name}={value}" for name, value in pairs))  # fmt: skip


def _effort(way: Way) -> str:
    return next((x.partition("=")[2] for x in way.options if x.partition("=")[0] in EFFORTS), "")  # fmt: skip


# ---- What the next provider would get -----------------------------------------------------------------------------------

_BUDGET: Final = 72_000
"""T3 hands on 64,000 bytes at most. A little more is looked at, because its own count can't be repeated to the byte."""
_HEAD: Final = 420
"""What it writes in front of each of them, in bytes."""
_OUTPUT: Final = 2000
_COMMANDS: Final = 60
_TALKS: Final = "user_message", "assistant_message", "proposed_plan", "error"


def _talk(kinds: Collection[str], order: Literal["", "DESC"]) -> str:
    """The conversation in its order, the oldest or the newest first. In the words of T3's index for it, or that would not be used.
    So whoever stops after a few rows has read no more than those."""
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
_HASH: Final = re.compile(
    r"(?:(?:mcp|thread):(?:[a-z-]+:)?)?(?:[0-9a-f]{7,64}|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})"
)
"""Also with what stands before it in the address of a thread."""
_HERE: Final = re.compile(r"localhost|127\.0\.0\.1|\[::1\]|/run/|//x:x@")
_GUESSED: Final = ("possible", "password", "dsn")
# "report.py:520-560" behind such a word is a place in a file.
_PLACE: Final = re.compile(r"[\w./-]+\.[A-Za-z]{1,5}:\d+(?:[-–:,]\d+)*")
# A guess takes the stars of a word in bold for the signs of a password. They close behind it.
_BOLD: Final = re.compile(r"(\*+|_+)[A-Za-z]+(?:-[A-Za-z]+)*")
# "The password is read right before …" says something about it. "The password is sunshine and …" names one, and so does one in quotes.
# Behind the first verb: what comes after a second one or a quote can be the middle of a longer password.
_IS: Final = re.compile(
    r"(?i)\b(?:pass\w+|pwd)\b(?:(?!\b(?:is|was|are)\b)[^\"'`“”‘’*_:=\n]){1,60} ?\b(?:is|was|are) \Z"
)
_GOES: Final = re.compile(r" (?!and\b)[a-z]")
"""What is taken for a secret because of the words beside it. A key or a token is one wherever it stands."""


class Part(NamedTuple):
    """Something that would go to another provider with a conversation, and when it was said or done."""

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
    """What T3 hands to another provider, each with the ID of its item: first the last word of each side and the first one, then the
    last command, and then as much of the conversation as fits, the newest first. Commands take what is left. It is read only until
    nothing fits any more: all of a long one takes ten seconds on a slow disk. Two that say the same count twice, as they do in T3."""
    left, got = _BUDGET, dict[str, Part]()
    for id_, one in chain(*all_):
        if left <= _HEAD:
            break
        size = len(json.dumps(one.text, ensure_ascii=False).encode(errors="replace")) + _HEAD  # fmt: skip
        if id_ not in got and size <= left:
            got[id_], left = one, left - size
    return [*got.values()]


def _machine(value: str) -> bool:
    """Whether this is what one of our machines is called, also without the beginning: "checks-4" of "acme-checks-4". Beside it can
    be what makes it bold or ends the sentence. Digits alone are no name, or the end of "office-4829" would let a PIN through."""
    value = value.strip("*_.,:;()")
    if not any(map(str.isalpha, value)):
        return False
    try:
        machines: object = host.settings(paths.resolve()).get("machines", {})
    except HarnessError:
        machines = {}
    names = [platform.node(), *(cast(dict[str, object], machines) if isinstance(machines, dict) else ())]  # fmt: skip
    return any(f"-{name}".endswith(f"-{value}") for name in names)


def _says(text: str, one: credential_text.Found, before: str) -> bool:
    """Whether this place is one word of an ordinary sentence that has such a word in it."""
    word = text[one.start : one.end]
    if one.kind == "password":
        plain = word.isalpha() and word.islower()
        return plain and bool(_IS.search(before) and _GOES.match(text, one.end))
    bold = _BOLD.fullmatch(word) if one.kind.startswith("possible") else None
    line = text[one.end : one.end + 200].partition("\n")[0]
    return bold is not None and bold[1] in line


def secret(text: str) -> str:
    """What in this text could open something. Not a hash, an ID or the name of one of our machines beside such a word, not a word
    that only says something about it, and not the sign-in of a database that a script makes on this machine for itself."""
    for one in credential_text.find(text):
        value, before = text[one.start : one.end].strip("\"'` "), text[max(0, one.start - 80) : one.start]  # fmt: skip
        if (
            one.sure
            and not (
                one.kind.startswith("possible")
                and (
                    _HASH.fullmatch(value) or _PLACE.fullmatch(value) or _machine(value)
                )
            )
            and not (
                one.kind.startswith(_GUESSED)
                and _HERE.search(before + text[one.start : one.end + 80])
            )  # fmt: skip
            and not _says(text, one, before)
        ):
            return one.kind
    return ""


def conversation(thread: str) -> tuple[bool, str]:
    """Whether a thread is short, and what secret would go to another provider with it, and where that stands. Without what waits
    for it, because that changes while it stands still (`waits_with`)."""
    with t3_runs.table_reader(_COLUMNS, _INDEXES, functions=_FUNCTIONS) as db:

        def talk(order: Literal["", "DESC"], *kinds: str) -> Iterator[tuple[str, Part]]:
            rows = db.execute(_talk(kinds, order), (thread,))
            return ((id_, Part(*one)) for id_, *one in rows)

        sides = "user_message", "assistant_message"
        said = [one.text for _, one in islice(talk("", *sides), FEW)]
        short = len(said) < FEW and sum(map(len, said)) < LETTERS
        ends = (*(talk("DESC", one) for one in sides), talk("", sides[0]))
        firm = [one for each in ends for one in islice(each, 1)]
        done = ((id_, Part("command_execution", f"{a or ''}\n{b or ''}", at)) for id_, a, b, at in db.execute(_DONE, (thread,)))  # fmt: skip
        return short, _found(handed_on(firm, islice(done, 1), talk("DESC", *_TALKS), done))  # fmt: skip


def waits_with(thread: str) -> str:
    """What secret stands in what nobody has read of a thread that stands still. It would go along to another provider."""
    with t3_runs.table_reader(_COLUMNS, _INDEXES, functions=_FUNCTIONS) as db:
        rows = db.execute(_LIES, (json.dumps([thread]),)).fetchall()
    return _found(Part("queued", text or "", at) for _, at, _, text in rows)


def _found(parts: Iterable[Part]) -> str:
    for one in parts:
        if kind := secret(one.text):
            at, where = _seconds(one.at), _WHERE.get(one.kind, "in an error of")
            when = time.strftime("%d %b %H:%M %Z", time.localtime(at)) if at else "an unknown time"  # fmt: skip
            return f"{kind}, {where} {when}"
    return ""


def typed(names: Collection[str]) -> dict[str, float]:
    """Since when words of its user lie at a thread that stands still, and nobody has read them."""
    with t3_runs.table_reader(_COLUMNS, _INDEXES, functions=_FUNCTIONS) as db:
        rows = db.execute(_LIES, (json.dumps([*names]),)).fetchall()
    # The oldest comes last, so it stays.
    return {thread: _seconds(at) for thread, at, typed_, _ in reversed(rows) if typed_}


# ---- Who has room -------------------------------------------------------------------------------------------------------


@dataclass
class Room:
    """What T3 on this machine knows of each provider now. While nobody uses it, it reads what is used only if somebody asks for
    that (`limits_read`)."""

    catalog: Catalog
    # INSTANCE/LINE, in the order in which the roster names them for a writer.
    lines: list[str]
    # When an account of each was empty last. What was read before that says nothing.
    empty: dict[str, float] = field(default_factory=dict[str, float])

    def has(self, way: Way) -> bool:
        from harness_core import roster_advice

        since = self.empty.get(way.instance, 0.0)
        return way.instance in self.catalog.ready() and roster_advice.has_room(self.catalog, way.instance, way.model, ROOM, since)  # fmt: skip

    def others(self, stop: Stop) -> list[Way]:
        return self.beside(stop.now.instance, stop.effort)

    def beside(self, own: str, effort: str) -> list[Way]:
        """The other providers in the order of the roster, each with the model of its line. The effort stays, or the nearest that
        this model has takes its place."""
        from harness_core.catalog import nearest

        found: dict[str, Way] = {}
        for selector in self.lines:
            instance, _, line = selector.partition("/")
            if instance == own or instance in found:
                continue
            said = self.catalog.resolve(instance, line, effort or None)
            if said.get("code") == "effort_unsupported":
                said = self.catalog.resolve(instance, line, nearest(effort, said["efforts"]))  # fmt: skip
            if said["ok"]:
                its = said["target"]
                options = tuple(f"{k}={v}" for k, v in its.get("options", {}).items())
                found[instance] = Way(instance, its["model"], options)
        return [*found.values()]


def room() -> Room:
    from harness_core import limits_read, roster_advice
    from harness_core.catalog import Catalog

    with t3_runs.table_reader(_COLUMNS, _INDEXES, functions=_FUNCTIONS) as db:
        empty = {str(by): _seconds(at) for by, at in db.execute(_EMPTY)}
    catalog = limits_read.fresh(paths.resolve(), Catalog(), empty, ROOM)
    lines = roster_advice.Advice(catalog).policy.orders["writer"]["lines"]
    return Room(catalog, lines, empty)


def filtered(names: Collection[str]) -> set[str]:
    """The providers whose own filter has stopped one of these threads of this machine."""
    with t3_runs.table_reader(_COLUMNS, _INDEXES, functions=_FUNCTIONS) as db:
        return {str(by) for (by,) in db.execute(_FILTERED, (json.dumps([*names]),))}


def reads_instead(target: Mapping[str, Any], wrote: Collection[str], barred: Collection[str], here: str) -> dict[str, Any]:  # fmt: skip
    """Who reads a commit if the account of this reader is empty: the same one if it has room again, or else one on this machine
    whose provider is neither its own nor has written any of it, nor is one of the `barred`. Nothing if there is none."""
    options = tuple(f"{name}={value}" for name, value in target.get("options", {}).items())  # fmt: skip
    its, has = Way(target["providerInstanceId"], target["model"], options), room()
    if target.get("environmentId", here) == here and has.has(its):
        return {**target}
    ways = has.beside(its.instance, _effort(its)) if wrote else []
    way = next((way for way in ways if way.instance not in {*wrote, *barred} and has.has(way)), None)  # fmt: skip
    if not way:
        return {}
    chosen = dict(one.split("=", 1) for one in way.options)
    return {"providerInstanceId": way.instance, "model": way.model, "options": chosen}


# ---- What to do ---------------------------------------------------------------------------------------------------------


def step(
    stop: Stop,
    before: Collection[tuple[str, float]],
    now: float,
    has: Callable[[Way], bool],
    others: Callable[[Stop], Sequence[Way]],
    looks: Callable[[Stop], tuple[bool, str]],
) -> Step:
    """What becomes of a stop now. `before` is with which providers this thread was started again after other stops, and when.
    It changes nothing and asks nobody but those three, so what has happened can be put through it as well."""
    if stop.alone:
        return Step(ALONE)
    # It may be set to another provider already, by hand or because only its start has failed. Then that one is a way like every
    # other, the first of them, and has to keep to the same rules.
    moved = stop.now.instance != stop.by
    ways = [*([stop.now] if moved else []), *others(stop)]
    own = next((way for way in ways if way.instance == stop.by), None) if moved else stop.now  # fmt: skip
    if stop.stays == _NAMED and not (own and has(own)):
        # Whoever leads it hears that at once, because nobody else does anything about it.
        return Step(WAITS, 0, _as_said(stop, _NAMED))
    if now < stop.first + WAIT_S:
        return Step(SOON, stop.first + LATE_S)
    if stop.resets and -T3_S < stop.resets - now < NEAR_S:
        return Step(SOON, stop.resets + T3_S + EACH_S)
    waits = Step(WAITS, 0 if not stop.resets or stop.resets - stop.first > SOON_S else stop.resets + T3_S + EACH_S)  # fmt: skip
    # What was tried before its lead has said something counts no more.
    if sum(at > max(stop.well, stop.worded) for _, at in before) >= TIMES:
        return waits._replace(until=0, why=_as_said(stop, "it has stopped again after each of three starts, so you decide how it goes on"))  # fmt: skip
    lately = {instance for instance, at in before if at > max(now - AGAIN_S, stop.worded)}  # fmt: skip
    free = [way for way in ways if way.instance not in {stop.by, *lately, *stop.filtered} and has(way)]  # fmt: skip
    back = Step(SENT, stop.first + LATE_S, way=own) if own and own.instance not in lately and has(own) else None  # fmt: skip
    if back and not moved:
        return back
    what = _elsewhere(stop, now, free, lately, waits, looks)
    return back if back and not what.way else what


def _as_said(stop: Stop, why: str, cannot: str = "") -> str:
    """Its lead hears as well why it doesn't go on as they have said."""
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
    """With which of these other providers it goes on, or why with none."""
    never_, cannot = stop.stays in (_NAMED, _UNREAD_RULE), ""

    def stays(why: str, ways: Sequence[Way] = ()) -> Step:
        return waits._replace(why=_as_said(stop, why, cannot), ways=tuple(ways))

    wanted = [way for way in free if way.instance == stop.word and not never_]
    if stop.word and not wanted and not never_:
        cannot = "whose filter has stopped it before" if stop.word in stop.filtered else "with which it has stopped again" if stop.word in lately else "which has no room now"  # fmt: skip
    elif wanted and stop.word == GEMINI and not looks(stop)[0]:
        wanted, cannot = [], "for which its conversation is too long"
        free = [way for way in free if way.instance != GEMINI]
    if wanted and stop.stays:
        # Only its lead knows who wrote what it reads. So it goes there and nowhere else.
        stop, free = stop._replace(stays=""), wanted
    elif wanted:
        free.sort(key=lambda way: way.instance != stop.word)
    if stop.stays and stop.stays != _READER:
        return stays(stop.stays)
    if stop.stays:
        # Some minutes for what it has begun last. After that its lead decides, because another provider ends it.
        short, holds = (
            looks(stop) if free and not _finishes(stop, now) else (False, "-")
        )
        may = [way for way in free if not holds and (short or way.instance != GEMINI)]
        why = f", and {_HOLDS.format(holds)}" if holds not in ("", "-") else ""
        return stays(stop.stays + why, may)
    kept = [
        way for way in free if way.instance in stop.kept and way.instance != stop.word
    ]
    free = [way for way in free if way not in kept]
    if free and stop.busy:
        if 0 < stop.resets - now <= SOON_S:
            return stays("something of it still runs in the background, which another provider would end")  # fmt: skip
        if _finishes(stop, now):
            return Step(SOON, stop.first + LATE_S)
    if not free and not kept:
        out = " and ".join(NAMES.get(one, one) for one in stop.filtered if one != stop.by)  # fmt: skip
        its = f" (the filter of {out} has stopped it before)" if out else ""
        return stays(f"no other provider has room that may take it{its}")
    short, holds = looks(stop)
    if holds:
        return stays(_HOLDS.format(holds))
    if way := next((way for way in free if short or way.instance != GEMINI), None):
        return Step(SENT, stop.first + LATE_S, way=way)
    if may := [NAMES.get(way.instance, way.instance) for way in kept if short or way.instance != GEMINI]:  # fmt: skip
        return stays(KEPT.format(" and ".join(may)))
    return stays("only Gemini has room, and its conversation is too long for that")


def _finishes(stop: Stop, now: float) -> bool:
    """Whether it may still finish what it has begun last in the background."""
    return stop.behind == "fresh" and now < stop.stood + ENDS_S


def _rows(state: Path) -> list[sqlite3.Row]:
    with migration_view.opened(desk.store(state)) as db:
        there = "SELECT 1 FROM sqlite_master WHERE name = 'desk_limits'"
        if db is None or not db.execute(there).fetchone():
            return []
        db.row_factory = sqlite3.Row
        return db.execute("SELECT * FROM desk_limits").fetchall()


def _why(step_: Step, opened: bool) -> str:
    """Why it waits, and behind that each way that is open to whoever waits for it. If one was open before and none is now, an
    empty one says so."""
    ways = [" ".join((f"{x.instance}/{x.model}", *x.options)) for x in step_.ways]
    return "\t".join((step_.why, *(ways or ([""] if opened else []))))


def _note(state: Path, kept: Mapping[str, sqlite3.Row], found: Collection[tuple[Stop, Step]], now: float) -> bool:  # fmt: skip
    """Write down what is new. True if whoever waits for one of them is to hear something else than before."""

    def opened(stop: Stop) -> bool:
        """Whether there was a way for this thread at any time since a turn of it ended well last."""
        rows = (x for x in kept.values() if x["thread"] == stop.thread)
        return any("\t" in x["why"] and x["stopped"] > stop.well for x in rows)

    new = [
        (stop, step_, why)
        for stop, step_ in found
        for old, why in [(kept.get(stop.run), _why(step_, opened(stop)))]
        # What was started stays so until T3 shows it.
        if old is None
        or old["how"] != SENT
        and (old["how"], old["until"], old["why"], old["stopped"])
        != (step_.how, step_.until, why, stop.first)  # fmt: skip
    ]
    if new:
        with desk.writing(state, also=_DDL) as db:
            db.executemany(
                """INSERT INTO desk_limits(run, thread, stopped, by, resets, how, until, why) VALUES(?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8)
                   ON CONFLICT(run) DO UPDATE SET stopped = ?3, how = ?6, until = ?7, why = ?8 WHERE how <> 'sent'""",
                [
                    (
                        s.run,
                        s.thread,
                        s.first,
                        s.by,
                        s.resets,
                        SOON if x.how == SENT else x.how,
                        x.until,
                        why,
                    )
                    for s, x, why in new
                ],  # fmt: skip
            )
            db.execute("DELETE FROM desk_limits WHERE stopped < ?1 AND at < ?1 AND how IN ('sent', 'over')", (now - KEPT_S,))  # fmt: skip
    return bool(new)


def _claims(state: Path, stop: Stop, way: Way, now: float) -> bool:
    """Take this start for this process: once for each stop, and no more than `MOST` in a minute."""
    with desk.writing(state, also=_DDL) as db:
        begun = db.execute("SELECT count(*) FROM desk_limits WHERE at > ? AND at <= ?", (now - MINUTE_S, now)).fetchone()[0]  # fmt: skip
        if begun >= MOST:
            return False
        took = db.execute(
            "UPDATE desk_limits SET how = 'sent', goes = ?, at = ?, why = '' WHERE run = ? AND at < ?",
            (way.instance, now, stop.run, now - RETRY_S),
        )
        return took.rowcount == 1


SAID: Final = "its lead has said "
KEPT: Final = "only {} would have room, and this machine keeps that account for readers, so nobody else goes there by itself"  # fmt: skip
_WAS_KEPT: Final = re.compile(
    re.escape(KEPT).replace(r"\{\}", "([A-Z][a-z]+)(?: and .+)?")
)
_GIVES_BACK: Final = "Of what you still have to read, give back what your new provider has written, and say so."


def words(stop: Stop, way: Way, ended: bool = False, waited: str = "") -> str:
    """`ended` is whether something of it that ran in the background was ended for that, and `waited` why it stood still until now."""
    whose = NAMES.get(stop.by, stop.by)
    with_ = "It has room again, so you go on with it."
    if way.instance != stop.by:
        # Its title goes on naming the old one.
        its = NAMES.get(way.instance, way.instance)
        with_ = f"Until then you worked with {whose}, and from now on you work with {its} ({way.model}), whatever your title says. If you sign a commit, sign it as {its} from now on and no longer as {whose}, because a reader is chosen by that."  # fmt: skip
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
    if way.instance != stop.by and reads(stop.title):
        behind += f" {_GIVES_BACK}"
    if waited:
        behind += f" You have stood still until now, because {waited}.{' Your lead has let you go there.' if stop.word == way.instance else ''}"
    return f"{_OURS}{desk.clock(stop.first)}, because {whose}'s account had no room left. {with_} Your task and every earlier instruction still stand. {said_} {behind}"  # fmt: skip


def _starts(
    state: Path,
    stop: Stop,
    way: Way,
    now: float,
    ours: Collection[str] = (),
    waited: str = "",
) -> bool:
    """Let it go on, if T3 still says the same of it. If T3 doesn't answer, a later look finds it standing there and tries again.
    `ours` are the runs after which Stop was pressed here, and by nobody else."""
    from harness_core import move_t3

    if not _claims(state, stop, way, now):
        return False
    # To claim it can take seconds, and a lead may have written to it in this moment.
    last = stops([stop.thread], ours).get(stop.thread)
    if last is None or (last.run, last.alone, last.now, last.begins) != (stop.run, "", stop.now, 0):  # fmt: skip
        _undone(state, stop, 0.0)
        return False
    try:
        ended = way != stop.now and _changes(state, stop, way)
        if ended and ((after := stops([stop.thread], [stop.run]).get(stop.thread)) is None or after.run != stop.run or after.begins):  # fmt: skip
            # Somebody has written to it while T3 ended the rest. So it goes on already.
            _undone(state, stop, 0.0)
            return False
        if way.instance != stop.by:
            # Now, because its turn can end before the others are started, and then T3 begins with what waits.
            _holds_none(state, stop, way)
            _along(state)
        # Once more, because that can take seconds.
        _holds_none(state, stop, way)
        if way != stop.now or way.instance != stop.by:
            since = datetime.fromtimestamp(time.time() - BEGINS_S, UTC).isoformat()
            try:
                with t3_runs.table_reader(
                    _COLUMNS, _INDEXES, functions=_FUNCTIONS
                ) as db:
                    if not db.execute(_STILL_LAST, (stop.run, ended or stop.run in ours, since)).fetchone():  # fmt: skip
                        raise _Later
            except (OSError, sqlite3.Error, HarnessError) as exc:
                # Nothing was sent. Leave this one for the next look so the others can start and their queues can resume.
                raise _Later(
                    f"the last check could not read T3 ({type(exc).__name__})"
                ) from exc
        move_t3.t3("thread", "send", stop.thread, "-", text=words(stop, way, ended, waited), seconds=ANSWER_S)  # fmt: skip
    except _Later as later:
        _undone(state, stop, 0.0, str(later))
        return False
    except move_t3.Changed, move_t3.Refused, move_t3.Lost:
        # It may have arrived all the same. If it hasn't, it is tried again.
        _undone(state, stop, now)
        return False
    return True


class _Later(Exception):
    """It can't have another provider now, and it is worth waiting."""


def _holds_none(state: Path, stop: Stop, way: Way) -> None:
    """Right before anything goes to another provider than the one that has stopped it. Until then somebody can write to it, and a
    command can bring its output, at the latest when T3 ends it. T3 puts that into an item that is there already. So all of it is
    searched anew, which takes a second at most."""
    if way.instance != stop.by and _searches(state, stop)[1]:
        raise _Later


def _changes(state: Path, stop: Stop, way: Way) -> bool:
    """Give it the other provider. True if something was ended for that.

    T3 refuses as long as it knows of a command in the background, also of one that is long gone. Then Stop is pressed, or the
    thread would stand still for as long as T3 thinks so. If its own account has room again soon, it rather waits, and some
    minutes also for what it has begun last."""
    from harness_core import move_t3

    options = [part for one in way.options for part in ("--option", one)]

    def change() -> None:
        _holds_none(state, stop, way)
        move_t3.t3("thread", "configure", stop.thread, "--provider", way.instance, "--model", way.model, *options, seconds=ANSWER_S)  # fmt: skip

    try:
        change()
        return False
    except move_t3.Busy:
        now = time.time()
        _marks(state, stop, "busy", now)
        if 0 < stop.resets - now <= SOON_S or _finishes(stop, now):
            raise _Later from None
    # Before it is pressed, or the next look would take it for the Stop of a person if this one ends here.
    _marks(state, stop, "pressed", now)
    move_t3.order(stop.thread, "thread.stop")
    until = time.monotonic() + STOPS_S
    while True:
        try:
            change()
            return True
        except move_t3.Busy:
            if time.monotonic() > until:
                raise
        time.sleep(1)


def _marks(state: Path, stop: Stop, what: Literal["busy", "pressed"], at: float) -> None:  # fmt: skip
    with desk.writing(state, also=_DDL) as db:
        db.execute(f"UPDATE desk_limits SET {what} = ? WHERE run = ?", (at, stop.run))


def _along(state: Path) -> set[str]:
    """What still waits for the provider that a thread has left because its account was empty goes along to the one it works with
    now, or T3 would take the thread back with it (`waiting.KEEPS`). It does not matter who let the thread go on. What looks like a
    secret stays with the old provider. Returns the threads for which that has failed now."""
    from harness_core import move_t3

    # Whoever goes on or is being started, also if the answer to that got lost. Of nobody else: a person may have set the provider
    # of a thread that stays where it is.
    left = {(row["thread"], row["by"]) for row in _rows(state) if row["how"] in (SENT, OVER) or row["how"] == SOON and row["goes"]}  # fmt: skip
    if not left:
        return set()

    def lie() -> dict[str, tuple[str, ...]]:
        with t3_runs.table_reader(_COLUMNS, _INDEXES, functions=_FUNCTIONS) as db:
            rows = db.execute(_LEFT, (json.dumps([json.dumps(one) for one in left]),)).fetchall()  # fmt: skip
        return {run: tuple(its) for run, *its in rows}

    found = lie()
    waits = [move_t3.Queued(thread, run, text, json.loads(model)) for run, (model, thread, text, _) in found.items() if text and not secret(text)]  # fmt: skip

    def same(one: move_t3.Queued) -> bool:
        # A new one each time: a reader sees T3 as it was when it was opened.
        with t3_runs.table_reader(_COLUMNS, _INDEXES, functions=_FUNCTIONS) as db:
            return db.execute(_STILL, (one.run,)).fetchone() == found[one.run]

    if waits:
        # If T3 doesn't do it, each thread still reads at its next step what waits for it, and how to do that where it is.
        with suppress(move_t3.Changed, move_t3.Refused, move_t3.Lost):
            move_t3.take_along(waits, same)
        # T3 may have refused one of them without a word.
        still = lie()
        return {one.thread for one in waits if one.run in still}
    return set()


def _lets_go(state: Path, but: Collection[str]) -> None:
    """T3 holds back the messages that waited for a thread when Stop was pressed. Once it goes on they follow, or nobody would
    ever read them. Not of these: a message of theirs would still take them back to the provider that they have left."""
    from harness_core import move_t3

    pressed = {row["run"]: row for row in _rows(state) if row["pressed"] and row["thread"] not in but}  # fmt: skip
    if not pressed:
        return
    with t3_runs.table_reader(_COLUMNS, _INDEXES, functions=_FUNCTIONS) as db:
        rows = [(run, held) for run, goes, held in db.execute(_HELD, (json.dumps([*pressed]),)) if goes or pressed[run]["how"] == SENT]  # fmt: skip
    done: list[tuple[str]] = []
    # harness: allow-loop-io as many as were started since the last look, five in a minute at most
    for run, held in rows:
        with suppress(move_t3.Changed, move_t3.Refused, move_t3.Lost):
            if held:
                move_t3.order(pressed[run]["thread"], "queue.resume")
            done.append((run,))
    if done:
        with desk.writing(state, also=_DDL) as db:
            db.executemany("UPDATE desk_limits SET pressed = 0 WHERE run = ?", done)


def _undone(state: Path, stop: Stop, at: float, why: str = "") -> None:
    """Nobody is to read that it has gone on. `at` is when it was tried. If it wasn't, nothing that waits for it goes along either."""
    with desk.writing(state, also=_DDL) as db:
        db.execute("UPDATE desk_limits SET how = 'soon', at = ?1, goes = CASE WHEN ?1 > 0 THEN goes ELSE '' END, why = ?2 WHERE run = ?3", (at, why, stop.run))  # fmt: skip


def _settles(state: Path, kept: Collection[sqlite3.Row], stand: Collection[str]) -> bool:  # fmt: skip
    """Those that stand still no longer. If T3 has started one, whoever waits for it hears that, unless they knew the time."""
    gone = {row["run"]: row for row in kept if row["how"] in OPEN and row["run"] not in stand}  # fmt: skip
    if not gone:
        return False
    with t3_runs.table_reader(_COLUMNS, _INDEXES, functions=_FUNCTIONS) as db:
        after = {run: json.loads(said or "[null, null]") for run, said in db.execute(_AFTER, (json.dumps([*gone]),))}  # fmt: skip
    rows: list[tuple[str, str, float, str]] = []
    for run, row in gone.items():
        message, began = after.get(run, (None, None))
        at = _seconds(began)
        if row["at"] and at >= int(row["at"]):
            # T3 had taken our message, although its command said nothing or failed.
            rows.append((SENT, row["goes"], row["at"], run))
        elif row["until"] and str(message or "").startswith(_BY_T3):
            rows.append((SENT, row["by"], at, run))
        else:
            rows.append((OVER, "", 0.0, run))
    with desk.writing(state, also=_DDL) as db:
        db.executemany("UPDATE desk_limits SET how = ?, goes = ?, at = ? WHERE run = ? AND how <> 'sent'", rows)  # fmt: skip
    return True


def look(state: Path, world: World, now: float) -> float:
    """Decide about every stop of this machine, and start what can go on. Returns when to look again, and 0 if there is nothing."""
    names = {ask.sender[1] for ask in world.asks if ask.kind == desk.LIMIT and ask.sender[0] == world.here}  # fmt: skip
    kept = _rows(state)
    names |= {row["thread"] for row in kept if row["how"] in OPEN}
    ours = {row["run"] for row in kept if row["pressed"] > now - SAID_S}
    began = time.monotonic()
    found = {id_: stop for id_, stop in stops(names, ours).items() if stop.alone != CLOSED} if names else {}  # fmt: skip
    news = _settles(state, kept, {stop.run for stop in found.values()})
    # In this order: whoever goes on takes along what waits, and only then T3 lets go of that. Or it begins with the old provider.
    left = _along(state)
    if ours:
        _lets_go(state, left)
    if not names:
        return now + EACH_S if ours or left else 0.0
    of = {row["run"]: row for row in kept}
    readers = _readers(state, world, now) if found else set[str]()
    named = _never(found) if found else {}
    words_ = {ask.sender[1]: desk.word(world, ask, found[ask.sender[1]].stood) for ask in world.asks if ask.kind == desk.LIMIT and ask.sender[0] == world.here and ask.sender[1] in found}  # fmt: skip
    leading = {world.now(lead) for lead in world.led.values()}
    only_readers = _only_readers() if found else ()

    def turn(stop: Stop) -> tuple[int, float]:
        """Whoever leads others goes on first, and then what a release waits for."""
        first = 0 if (world.here, stop.thread) in leading else 1 if "release" in stop.title.lower() else 2  # fmt: skip
        return first, stop.first

    has: Room | None = None
    todo: list[tuple[Stop, Step]] = []
    for stop in sorted((stop for stop in found.values() if not stop.begins), key=turn):
        who = world.here, stop.thread
        if who_hears.not_known(world, who):
            stop = stop._replace(stays=stop.stays or "nobody knows who began it")
        elif not who_hears.leads(world, who):
            stop = stop._replace(alone="a person has begun it")
        elif stop.thread in readers:
            stop = stop._replace(alone="the harness has started it as a reader")
        if has is None:
            # T3 may read the accounts for that, which is no time of a start.
            has, began = room(), time.monotonic()
        old = of.get(stop.run)
        busy = bool(old and old["busy"] and stop.behind)
        word, worded = words_.get(stop.thread, ("", 0.0))
        stop = stop._replace(busy=busy, stays=named.get(stop.thread) or stop.stays, word=word, worded=worded, kept=() if reads(stop.title) else only_readers)  # fmt: skip
        before = [(row["goes"], row["at"]) for row in kept if row["thread"] == stop.thread and row["run"] != stop.run and row["at"]]  # fmt: skip
        what = step(stop, before, now, has.has, has.others, lambda one: _looks(state, of.get(one.run), one))  # fmt: skip
        if what.way and old and (kept_ := _WAS_KEPT.search(old["why"])):
            # It may have to wait its turn, and reads the reason once it goes on.
            what = what._replace(why=kept_[0])
        todo.append((stop, what))
    news |= _note(state, of, todo, now)
    # harness: allow-loop-io five in a minute at most, and none after LONG_S
    for stop, what in todo:
        if what.way and time.monotonic() - began < LONG_S:
            news |= _starts(state, stop, what.way, now, ours, what.why)
    if news:
        left = _along(state)
        _lets_go(state, left)
        # What the others read of it is said by the next look.
        desk.spread(state, now)
    todo = [(stop, what) for stop, what in todo if what.how != ALONE]
    due = [stop.begins + BEGINS_S for stop in found.values() if stop.begins]
    if not todo:
        # Or a queue would be held back for good if T3 has just refused to let go of it.
        due += [now + EACH_S] if left or ours else []
        return min(due) if due else 0.0
    due += [stop.first + WAIT_S for stop, _ in todo if stop.first + WAIT_S > now]
    # Of those that can go on now some may be left for the next minute.
    due += [now + MINUTE_S] if any(what.way or stop.busy and what.how == SOON for stop, what in todo) else []  # fmt: skip
    return min((*due, now + EACH_S))


@cache
def _rule() -> str:
    """By which rule somebody was looked at: that of the text, and what this file lets through."""
    return hashlib.sha256(Path(__file__).read_bytes() + credential_text.VERSION.encode()).hexdigest()[:12]  # fmt: skip


def _looks(state: Path, row: sqlite3.Row | None, stop: Stop) -> tuple[bool, str]:
    """What its conversation holds. That takes a moment, and doesn't change as long as it stands still. What waits for it does."""
    rule = _rule()
    # Another rule can find something else. A stop can last for days.
    if row and (row["secret"] or "").startswith(f"{rule} "):
        _, short, holds = row["secret"].split(" ", 2)
        return short == "short", holds or waits_with(stop.thread)
    return _searches(state, stop)


def _searches(state: Path, stop: Stop) -> tuple[bool, str]:
    """The same anew, for whoever asks next as well."""
    rule = _rule()
    is_short, holds = conversation(stop.thread)
    with desk.writing(state, also=_DDL) as db:
        db.execute("UPDATE desk_limits SET secret = ? WHERE run = ?", (f"{rule} {'short' if is_short else 'long'} {holds}", stop.run))  # fmt: skip
    return is_short, holds or waits_with(stop.thread)


def _readers(state: Path, world: World, now: float) -> set[str]:
    """Readers that the harness has started. `readings` starts another one if the account of one is empty."""
    from harness_core import readings

    its = readings.known(state, world, now)
    # One of them can have come from another machine since.
    return {id_ for machine, id_ in (world.now(one.reader) for one in its.readings) if machine == world.here}  # fmt: skip


def closes(state: Path, world: World, now: float) -> None:
    """Close each reader here whose piece has gone to another one because its account was empty. T3 would wake it once there is
    room, and it would read what somebody else has read long ago. Only if nothing else has ever come to it after that order and it
    hasn't been at work again (`_ORDER`). It stays there to be read, and a message brings it back."""
    from harness_core import move_t3, readings

    orders = {id_: order for (machine, id_), order in readings.known(state, world, now).taken_over().items() if machine == world.here}  # fmt: skip
    if not orders:
        return
    # harness: allow-loop-io a few readers at most, and each of them once
    for stop in stops(orders).values():
        if stop.alone or stop.begins or orders[stop.thread] not in _order(stop):
            continue
        with suppress(move_t3.Changed, move_t3.Refused, move_t3.Lost):
            # First this, or T3 may let it go on all the same.
            move_t3.order(stop.thread, "thread.stop")
            move_t3.t3("thread", "settle", stop.thread, seconds=ANSWER_S)


def _order(stop: Stop) -> str:
    """What has begun the turn that has stopped, if that is the last thing that came to this thread. Empty if it isn't."""
    with t3_runs.table_reader(_COLUMNS, _INDEXES, functions=_FUNCTIONS) as db:
        row = db.execute(_ORDER, (stop.run,)).fetchone()
    return str(row[0] or "") if row else ""


# ---- What whoever waits for it reads ------------------------------------------------------------------------------------


class Said(NamedTuple):
    """What a look says of a stop to the other machines."""

    until: float
    why: str
    goes: bool
    ways: Sequence[str] = ()
    # Whether there was a way at any time. That is news once. And what stands against a word of its lead. Each reason is news.
    opened: bool = False
    answers: str = ""


def said(state: Path) -> dict[str, Said]:
    """Of each stop that is still open, until when nobody need hear of it, why it waits, whether it goes on by itself, and with
    what a reader could."""
    return {
        row["run"]: Said(
            *(
                row["until"],
                why,
                row["how"] != ALONE,
                [x for x in ways if x],
                bool(ways),
            ),
            why if why.startswith(SAID) else "",
        )  # fmt: skip
        for row in _rows(state)
        if row["how"] != OVER
        for why, *ways in [row["why"].split("\t")]
    }


NOT_CODEX: Final = " Does it read who may see what, or a sign-in? Then not Codex: its own filter stops that midway."


def all_the_same(text: str, *ids: str) -> str:
    """How a lead lets these go on with the provider that is kept for readers. Empty if none is."""
    kept = _WAS_KEPT.search(text)
    return f" If it is to go there all the same: `harness desk let-go-on {' '.join(ids)} --with {kept[1].lower()}`." if kept else ""  # fmt: skip


def older(*threads: Address) -> str:
    """How to let these go on by hand, because their machine has a harness that doesn't know the word of a lead."""
    which = " and ".join(f'threadId="{id_}", environmentId="{machine}"' for machine, id_ in threads)  # fmt: skip
    whose = "its machine has" if len(threads) == 1 else "their machine has"
    return f"{whose} an older harness, so do it yourself with `t3_thread_configure` (another provider) and then `t3_thread_send`, for {which}"  # fmt: skip


def one_answer(names: Sequence[str], *ids: str) -> str:
    """How whoever waits for these readers lets them go on. Their own machine looks for a secret once more, takes along what waits
    for them, and starts them."""
    rest = (
        f" (or {' or '.join(name.lower() for name in names[1:])})" if names[1:] else ""
    )
    return f"`harness desk let-go-on {' '.join(ids)} --with {names[0].lower()}`{rest}"


def gone_on(state: Path, now: float) -> list[tuple[str, float, str, float]]:
    """Each thread that has gone on in the last day: when it stopped, with what it has gone on, and since when."""
    rows = [row for row in _rows(state) if row["how"] == SENT and row["at"] > now - SAID_S]  # fmt: skip
    last = {row["thread"]: row for row in sorted(rows, key=lambda row: row["at"])}
    return [
        (id_, row["stopped"], NAMES.get(row["goes"], str(row["goes"])), row["at"])
        for id_, row in last.items()
    ]


def resumes() -> bool | None:
    """Whether T3 lets a thread go on by itself once its account has room again. None without T3, or if it can't be read."""
    with suppress(OSError, ValueError, AttributeError):
        said_ = json.loads((paths.t3_home() / "userdata/settings.json").read_text())
        return said_.get("autoResumeLimitedThreads") is True
    return None


ODD: Final = (OSError, ValueError, LookupError, TypeError, AttributeError, sqlite3.Error, HarnessError)  # fmt: skip
"""What a look can fail by. Then its leads hear of a stop as of any other."""
