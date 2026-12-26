"""Who leads others, and the rules that only they need: the harness says them into their conversation by itself.

Whoever leads is known from T3 and never guessed from a text: a person has typed in the thread, or it has begun a helper. A helper to
which only its lead writes never gets them. What was said before in the same conversation goes out again in `said_once`, so this is
asked at each beginning and doesn't need to remember anything."""

from collections.abc import Mapping
from typing import Final

from harness_core import host, paths, places, rules_source, t3_runs, words

BEGINS: Final = (places.DELEGATE, places.LAUNCH, "create_threads")
"""With these calls a thread begins to lead, whatever became of the call."""

_T3: Final = "orchestration_v2_projection_"
_MESSAGES, _CHILDREN = _T3 + "messages", _T3 + "subagents"
_COLUMNS: Final[Mapping[str, Mapping[str, str]]] = {
    _MESSAGES: dict.fromkeys(("message_id", "thread_id", "role", "updated_at", "payload_json"), "TEXT"),
    _CHILDREN: dict.fromkeys(("subagent_id", "thread_id", "origin", "started_at"), "TEXT"),
}  # fmt: skip
_INDEXES: Final = {
    _MESSAGES + "_latest_user_idx": ("thread_id", "updated_at", "message_id"),
    _CHILDREN + "_thread_idx": ("thread_id", "started_at", "subagent_id"),
}
# A helper that the provider itself runs inside a turn makes nobody a lead: it reads the file of its provider and nothing else.
_LEADS: Final = f"""
    SELECT 1 FROM {_CHILDREN} c INDEXED BY {_CHILDREN}_thread_idx WHERE c.thread_id = ?1 AND c.origin = 'app_owned'
    UNION ALL
    SELECT 1 FROM {_MESSAGES} m INDEXED BY {_MESSAGES}_latest_user_idx
     WHERE m.thread_id = ?1 AND m.role = 'user' AND ({words.TYPED} OR {words.BROUGHT}) LIMIT 1
"""


def leads(thread: str) -> bool:
    """Whether a person has typed in this thread of T3, here or before it came to this machine, or it has begun a helper."""
    with t3_runs.table_reader(_COLUMNS, _INDEXES, functions=("coalesce", "glob", "json_extract", "json_valid")) as db:  # fmt: skip
        return db.execute(_LEADS, (thread,)).fetchone() is not None


def text(config: paths.HarnessPaths, thread: str, begins: bool = False) -> str:
    """The rules for whoever leads, if this thread does. Nothing where there are none. `begins` if it is just beginning a helper."""
    raw = host.read(rules_source.leads_file(config))
    return raw.decode().strip() if raw and (begins or leads(thread)) else ""
