"""Who leads others, and the rules that only they need: the harness says them into their conversation by itself.

Whoever leads is known from T3 and never guessed from a text: in the last day a person has typed in the thread, it has begun a helper
or a thread of its own, or it has taken over a lead's desk, or one of those it began was still at work. A helper to which only its lead
writes never gets them. Whoever led once and works alone since gets them again with the next helper that they begin: of 20 conversations that had them at a start, 19
began nobody. What was said before in the same conversation goes out again in `said_once`, so this is asked at each beginning and doesn't
need to remember anything."""

import heapq
import json
import re
import time
from collections.abc import Mapping
from operator import attrgetter
from pathlib import Path
from typing import Final

from harness_core import (
    desk,
    host,
    paths,
    places,
    rules_source,
    said_once,
    t3_runs,
    threads,
    unsaid,
    who_hears,
    words,
)

BEGINS: Final = (places.DELEGATE, places.LAUNCH, places.BULK)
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
_INSIDE: Final = "thread:subagent:"
"""A helper that the provider runs inside a turn makes nobody a lead. T3 calls its thread like this."""
_ITS, _SINCE = "json_extract(its.value, '$[0]')", "json_extract(its.value, '$[1]')"
_LEADS: Final = f"""
    SELECT {_ITS} FROM json_each(?) its
     WHERE EXISTS (SELECT 1 FROM {_CHILDREN} c INDEXED BY {_CHILDREN}_thread_idx WHERE c.thread_id = {_ITS} AND c.origin = 'app_owned'
                      AND (c.started_at >= {_SINCE} OR c.status = 'running'))
        OR EXISTS (SELECT 1 FROM {_MESSAGES} m INDEXED BY {_MESSAGES}_latest_user_idx
                    WHERE m.thread_id = {_ITS} AND m.updated_at >= {_SINCE} AND m.role = 'user' AND ({words.TYPED} OR {words.BROUGHT}))
"""


def leads(state: Path, thread: str, now: float) -> bool:
    """Whether this thread leads now."""
    return thread in leading(state, {thread: now})


def _began(state: Path, since: Mapping[str, float]) -> set[str]:
    """Which of these have begun a thread that is no child of theirs in T3, and that was begun or at work since then, on whichever
    machine and wherever it is by now. T3 has that only in the first message of each. The desk has it for all, and knows who has taken
    over since."""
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
    """In which of these threads of T3 a person has typed since a day before that moment, here or before it came to this machine, or
    which have a helper or a thread of their own that works or began since then, or have taken over somebody's desk. One question for
    all of them."""
    since = {thread: when - LEADS_S for thread, when in at.items()}
    ask = [(thread, time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(when))) for thread, when in since.items()]  # fmt: skip
    with t3_runs.table_reader(_COLUMNS, _INDEXES, functions=("coalesce", "glob", "json_extract", "json_valid")) as db:  # fmt: skip
        out = {str(thread) for (thread,) in db.execute(_LEADS, (json.dumps(ask),))}
    return out | desk.took_over(state, since) | _began(state, since)


def begins(name: str) -> bool:
    return name.endswith(BEGINS) and (
        name in BEGINS
        or name == f"mcp_t3-code_{places.DELEGATE}"
        or bool(re.fullmatch(places.MATCHER, name))
        or bool(re.fullmatch(rf"mcp__t3[-_]code__{places.BULK}", name))
    )


def _source(config: paths.HarnessPaths) -> tuple[rules_source.Source, str] | None:
    with unsaid.noted("rules"):
        return rules_source.source(config)
    return None


def _matching(
    source: rules_source.Source,
    machine: str,
    provider: str,
    event: str,
    state: Path,
    thread: str,
) -> str:
    mine = source.matching(provider, machine, event)
    extra = source.matching(rules_source.LEADS, machine, event) if thread else ()
    if extra and event == "edit":
        eligible = False
        with unsaid.noted("leads"):
            eligible = leads(state, thread, time.time())
        if not eligible:
            extra = ()
    ordered = heapq.merge(mine, extra, key=attrgetter("lines"))
    return "\n".join(said_once.foreign(rule.text) for rule in ordered)


def at_event(config: paths.HarnessPaths, provider: str, event: str, thread: str) -> str:
    found = _source(config)
    return _matching(*found, provider, event, config.state, thread) if found else ""


def text(
    config: paths.HarnessPaths, thread: str, begins: bool = False, *, provider: str = ""
) -> str:
    """The rules for whoever leads, if this thread does. Nothing where there are none. `begins` if it is just beginning a helper."""
    if not begins and not leads(config.state, thread, time.time()):
        return ""
    file = rules_source.leads_file(config)
    advice = ""
    if found := _source(config):
        source, machine = found
        if begins and provider:
            advice = _matching(
                source, machine, provider, "delegate", config.state, thread
            )
        rules = rules_source.written(
            source, rules_source.LEADS, machine, file, rules_source.starting(config)
        ).strip()
    else:
        raw = host.read(file)
        rules = rules_source.current(config, raw.decode().strip()) if raw else ""
    return "\n".join(
        filter(None, (advice, rules, _whole(config.state, thread, begins)))
    )


def _whole(state: Path, thread: str, begins: bool) -> str:
    """The question for whoever leads others in a project of which nobody has said yet who leads all of it. Whoever works alone there
    is asked nothing."""
    here = threads.machine()
    world = desk.glimpse(state, here) if here else None
    if not world or not who_hears.unsaid(world, me := (here, thread)):
        return ""
    if not begins and all(world.now(lead) != me for lead in world.led.values()):
        return ""
    return f"Nobody has said yet who leads all of this project, so what is about the whole of it goes to whoever leads the harness. If that is you, and not only a part of it: `{desk.LEADS}`, once."
