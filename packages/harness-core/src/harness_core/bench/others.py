"""Steps and messages of agents whose provider leaves no record that we read, such as Antigravity: T3 keeps them for every provider.

Claude and Codex are read from their own files, because those also hold what was done outside T3."""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, Final

from harness_core import t3_runs
from harness_core.errors import HarnessError

type Row = tuple[Any, ...]
"""One step or message: its ID, kind, time, what it is about (JSON), the run, how that ended, and the folder of the thread."""

_THREADS: Final = "orchestration_v2_projection_threads"
_RUNS: Final = "orchestration_v2_projection_runs"
_ITEMS: Final = "orchestration_v2_projection_turn_items"
_PROJECTS: Final = "projection_projects"
_COLUMNS: Final[dict[str, Mapping[str, str]]] = {
    _THREADS: dict.fromkeys(("thread_id", "project_id", "payload_json"), "TEXT"),
    _RUNS: {**dict.fromkeys(("run_id", "thread_id", "provider", "status", "completed_at"), "TEXT"), "ordinal": "INTEGER"},
    _ITEMS: {**dict.fromkeys(("turn_item_id", "run_id", "type", "updated_at", "payload_json"), "TEXT"), "ordinal": "INTEGER"},
    _PROJECTS: dict.fromkeys(("project_id", "workspace_root"), "TEXT"),
}  # fmt: skip
_INDEXES: Final = {
    _RUNS + "_thread_ordinal_idx": ("thread_id", "ordinal"),
    _ITEMS + "_run_ordinal_idx": ("run_id", "ordinal"),
}
OWN_FILES: Final = ("claudeAgent", "codex")
"""These are read from their own files (`history_sessions`)."""
_ABOUT: Final = "json_extract(i.payload_json, '$.text', '$.toolName', '$.input', '$.title', '$.fileName', '$.pattern')"  # fmt: skip
# By way of the runs: a thread can have a hundred thousand items, and only those of the runs since the last look are read.
_ASKED: Final = f"""
    SELECT r.thread_id, i.turn_item_id, i.type, coalesce(json_extract(i.payload_json, '$.completedAt'), i.updated_at), {_ABOUT}, i.run_id, r.status,
           coalesce(json_extract(t.payload_json, '$.worktreePath'), p.workspace_root, '')
      FROM json_each(?) k CROSS JOIN {_RUNS} r INDEXED BY {_RUNS}_thread_ordinal_idx ON r.thread_id = json_extract(k.value, '$[0]')
      CROSS JOIN {_ITEMS} i INDEXED BY {_ITEMS}_run_ordinal_idx ON i.run_id = r.run_id
      LEFT JOIN {_THREADS} t ON t.thread_id = r.thread_id LEFT JOIN {_PROJECTS} p ON p.project_id = t.project_id
     WHERE r.provider NOT IN ({", ".join("?" * len(OWN_FILES))}) AND (r.completed_at IS NULL OR r.completed_at >= json_extract(k.value, '$[1]'))
       AND i.type IN ({", ".join("?" * 7)}) AND json_valid(i.payload_json)
"""
FIRST_S: Final = 16 * 86_400
"""So far back goes the first look at a thread. That is what two weeks of the numbers need. T3's store can be some fifty gigabytes large."""
MESSAGE: Final = "assistant_message"
_KINDS: Final = (MESSAGE, "command_execution", "dynamic_tool", "file_change", "file_search", "web_search", "subagent")  # fmt: skip


def rows(since: Mapping[str, float]) -> dict[str, list[Row]]:
    """By thread, what was done there since then, in its order. A machine without T3 has none of these."""
    asked = [(thread, datetime.fromtimestamp(at, UTC).strftime("%Y-%m-%dT%H:%M:%S")) for thread, at in since.items()]  # fmt: skip
    functions, found = ("coalesce", "json_extract", "json_valid"), defaultdict[str, list[Row]](list)  # fmt: skip
    try:
        with t3_runs.table_reader(_COLUMNS, _INDEXES, functions=functions) as db:
            for thread, *row in db.execute(_ASKED, (json.dumps(asked), *OWN_FILES, *_KINDS)):  # fmt: skip
                found[thread].append(tuple(row))
    except HarnessError as exc:
        if exc.code != "t3_run_source_missing":
            raise
    return {thread: sorted(some, key=lambda row: row[2]) for thread, some in found.items()}  # fmt: skip
