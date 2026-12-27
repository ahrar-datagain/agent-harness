"""Who leads others, and the rules that only they need: the harness says them into their conversation by itself.

Whoever leads is known from T3 and never guessed from a text: in the last day a person has typed in the thread, it has begun a helper,
or it has taken over a lead's desk, or one of its helpers still works. A helper to which only its lead writes never gets them. Whoever
led once and works alone since gets them again with the next helper that they begin: of 20 conversations that had them at a start, 19
began nobody. What was said before in the same conversation goes out again in `said_once`, so this is asked at each beginning and doesn't
need to remember anything."""

import time
from collections.abc import Mapping
from pathlib import Path
from typing import Final

from harness_core import desk, host, paths, places, rules_source, t3_runs, words

BEGINS: Final = (places.DELEGATE, places.LAUNCH, "create_threads")
"""With these calls a thread begins to lead, whatever became of the call."""
LEADS_S: Final = 86_400
"""So long somebody leads after the last sign of it."""

_T3: Final = "orchestration_v2_projection_"
_MESSAGES, _CHILDREN = _T3 + "messages", _T3 + "subagents"
_COLUMNS: Final[Mapping[str, Mapping[str, str]]] = {
    _MESSAGES: dict.fromkeys(("message_id", "thread_id", "role", "updated_at", "payload_json"), "TEXT"),
    _CHILDREN: dict.fromkeys(("subagent_id", "thread_id", "origin", "status", "started_at"), "TEXT"),
}  # fmt: skip
_INDEXES: Final = {
    _MESSAGES + "_latest_user_idx": ("thread_id", "updated_at", "message_id"),
    _CHILDREN + "_thread_idx": ("thread_id", "started_at", "subagent_id"),
}
# A helper that the provider itself runs inside a turn makes nobody a lead: it reads the file of its provider and nothing else.
_LEADS: Final = f"""
    SELECT 1 FROM {_CHILDREN} c INDEXED BY {_CHILDREN}_thread_idx WHERE c.thread_id = ?1 AND c.origin = 'app_owned'
       AND (c.started_at >= ?2 OR c.status = 'running')
    UNION ALL
    SELECT 1 FROM {_MESSAGES} m INDEXED BY {_MESSAGES}_latest_user_idx
     WHERE m.thread_id = ?1 AND m.updated_at >= ?2 AND m.role = 'user' AND ({words.TYPED} OR {words.BROUGHT}) LIMIT 1
"""


def leads(state: Path, thread: str, now: float) -> bool:
    """Whether a person has typed in this thread of T3 in the last day, here or before it came to this machine, or it has a helper that
    works or began in that time, or it has taken over somebody's desk."""
    since = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(now - LEADS_S))
    with t3_runs.table_reader(_COLUMNS, _INDEXES, functions=("coalesce", "glob", "json_extract", "json_valid")) as db:  # fmt: skip
        if db.execute(_LEADS, (thread, since)).fetchone():
            return True
    return desk.took_over(state, thread, now - LEADS_S)


def text(config: paths.HarnessPaths, thread: str, begins: bool = False) -> str:
    """The rules for whoever leads, if this thread does. Nothing where there are none. `begins` if it is just beginning a helper."""
    raw = host.read(rules_source.leads_file(config))
    return raw.decode().strip() if raw and (begins or leads(config.state, thread, time.time())) else ""  # fmt: skip
