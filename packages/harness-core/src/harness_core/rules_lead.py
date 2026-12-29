import json
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Final

from harness_core import (
    desk,
    host,
    paths,
    places,
    rules_source,
    t3_runs,
    threads,
    who_hears,
    words,
)

BEGINS: Final = (places.DELEGATE, places.LAUNCH, "create_threads")
LEADS_S: Final = 86_400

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
_INSIDE: Final = "thread:subagent:"
_ITS, _SINCE = "json_extract(its.value, '$[0]')", "json_extract(its.value, '$[1]')"
_LEADS: Final = f"""
    SELECT {_ITS} FROM json_each(?) its
     WHERE EXISTS (SELECT 1 FROM {_CHILDREN} c INDEXED BY {_CHILDREN}_thread_idx WHERE c.thread_id = {_ITS} AND c.origin = 'app_owned'
                      AND (c.started_at >= {_SINCE} OR c.status = 'running'))
        OR EXISTS (SELECT 1 FROM {_MESSAGES} m INDEXED BY {_MESSAGES}_latest_user_idx
                    WHERE m.thread_id = {_ITS} AND m.updated_at >= {_SINCE} AND m.role = 'user' AND ({words.TYPED} OR {words.BROUGHT}))
"""


def leads(state: Path, thread: str, now: float) -> bool:
    return thread in leading(state, {thread: now})


def _began(state: Path, since: Mapping[str, float]) -> set[str]:
    if not (here := threads.machine()):
        return set()
    world, out = desk.glimpse(state, here), set[str]()
    for one, lead in world.led.items():
        if lead == desk.NOBODY or one[1].startswith(_INSIDE):
            continue
        me = world.now(lead)
        if me[0] != here or me[1] not in since or one == me:
            continue
        there = {one, world.now(one)} - {me}
        last = max(world.last.get(at, 0) for at in there)
        if max(last, world.noted.get(one, 0)) > since[me[1]]:
            out.add(me[1])
    return out


def leading(state: Path, at: Mapping[str, float]) -> set[str]:
    since = {thread: when - LEADS_S for thread, when in at.items()}
    ask = [(thread, time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(when))) for thread, when in since.items()]  # fmt: skip
    with t3_runs.table_reader(_COLUMNS, _INDEXES, functions=("coalesce", "glob", "json_extract", "json_valid")) as db:  # fmt: skip
        out = {str(thread) for (thread,) in db.execute(_LEADS, (json.dumps(ask),))}
    return out | desk.took_over(state, since) | _began(state, since)


def text(config: paths.HarnessPaths, thread: str, begins: bool = False) -> str:
    if not begins and not leads(config.state, thread, time.time()):
        return ""
    raw = host.read(rules_source.leads_file(config))
    rules = rules_source.current(config, raw.decode().strip()) if raw else ""
    return "\n".join(filter(None, (rules, _whole(config.state, thread, begins))))


def _whole(state: Path, thread: str, begins: bool) -> str:
    here = threads.machine()
    world = desk.glimpse(state, here) if here else None
    if not world or not who_hears.unsaid(world, me := (here, thread)):
        return ""
    if not begins and all(world.now(lead) != me for lead in world.led.values()):
        return ""
    return f"Nobody has said yet who leads all of this project, so what is about the whole of it goes to whoever leads the harness. If that is you, and not only a part of it: `{desk.LEADS}`, once."
