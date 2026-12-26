"""What several agents say is wrong with one of our tools, as a report on the harness lead's desk.

Keep only the complaints of the last day. Count each tree of threads once, even when a child and its parent
both explain the same failure. A report has two numbers: how many say it now, and how many at the last telling.
"""

import json
import os
import re
import sqlite3
import time
from collections import defaultdict
from collections.abc import Collection, Iterator
from datetime import UTC, datetime, tzinfo
from itertools import batched, chain
from pathlib import Path
from typing import Any, Final, NamedTuple

from harness_core import (
    credential_text,
    desk,
    history_rules,
    migration_view,
    neighbours,
    paths,
    radar,
    t3_runs,
    threads,
    who_hears,
    words,
)
from harness_core.errors import HarnessError

_DAY: Final = 86_400
_ENOUGH: Final = 3
_LIMIT_S: Final = 30
_BATCH: Final = 1_000
_NAME: Final = "noticed"

# The hook names in listener_work and the words agents use for them. A warning without a subject of its own
# still belongs to the harness if the agent names the hook. A bare "guard" is commonly part of the program under test.
_HINTS: Final = {
    "migrations": r"migrations?|(?:two|2|second|multiple) (?:ends?|heads?)|alembic",
    "same file": r"same (?:files?|place)|also edit\w*|overlapping edits?",
    "others": r"others|other (?:agents?|threads?)|neighbou?ring threads?|peer threads?",
    "radar": r"radar|file claims?|unowned (?:edits?|files?)",
    "waiting": r"waiting (?:list|hint|notice|messages?)|queued? messages?|messages? in the queue",
    "sent": r"sent messages?|delivery notice",
    "scale": r"scale|n\+1|n_plus_one\w*|loops? over|per row",
    "hand-over": r"hand[ -]?o(?:ver|ff)",
    "model versions": r"model[ -]versions?|record of models?",
    "compact": r"compaction|context (?:limit|left)|summ(?:ary|ing.up)",
    "clock": r"clock (?:hint|notice|warning)|time zone|(?:harness|hook)'?s? clock",
    "places": r"work place|placement",
    "begins": r"session start|opening brief",
    "checks": r"after (?:an |the )?edit|background checks?",
    "leftovers": r"leftover processes|processes left",
    "tickets": r"ticket links?|issue links?|ticket reminder",
}
_SUBJECTS: Final = {
    name: re.compile(rf"\b(?:{pattern})\b") for name, pattern in _HINTS.items()
}
_HINT: Final = re.compile(
    r"\b(?:harness|hook|hint|notice|reminder|warning|sensor|whisper|alert|n_plus_one\w*)\b"
)
_COMMAND: Final = re.compile(r"\bharness\s+([a-z][a-z0-9-]*)\b")
_FAULT: Final = re.compile(
    r"(?:\b|(?=: ))(?:false (?:alarm|positive|negative)|wrongly|incorrectly|mislead\w*|untrue|not true|"
    r"no longer (?:true|holds)|noise|bogus|does(?:n't| not) (?:apply|hold|work|exist|see|find)|"
    r"can't be used|mistook|out[ -]of[ -]date|"
    r"(?:is |was |looks |seems |still |: )(?:wrong|incorrect|stale|outdated|broken)|"
    r"(?:wrong|incorrect|stale|outdated|broken) (?:hint|notice|warning|reminder|hook))\b"
)
_FAILED: Final = re.compile(
    r"\b(?:fails?|failed|crash(?:es|ed)?|hangs?|timed out|timeout|bug)\b"
)
_REFUSED: Final = r"\b(?:refus(?:ed|es)|reject(?:ed|s)|blocked|denied|failed|ignored)\b"
_SEND: Final = re.compile(
    rf"\b(?:steer|t3_thread_send)\b['\"]? (?:to [^,:;]{{1,42}} )?(?:was |is |got )?{_REFUSED}|{_REFUSED} (?:the )?['\"]?steer\b|"
    rf"\bt3 (?:had |has )?{_REFUSED}.{{0,36}}\bmessages?\b|"
    rf"\bmessages?\b.{{0,42}}(?:\bt3 (?:had |has )?{_REFUSED}|{_REFUSED}.{{0,16}}\bt3\b)"
)
_TICKET: Final = re.compile(
    r"\b(?:tracker|link_issue|(?:ticket|issue) link|link(?:ing)? (?:the |a )?(?:ticket|issue))\b"
)
_NO_LINK: Final = re.compile(
    rf"{_REFUSED}|\b(?:fails|no (?:issue |ticket )?tracker|doesn't know|can't (?:find|link)|cannot (?:find|link))\b"
)
_T3: Final = re.compile(
    rf"\b(?:t3 (?:on [\w.-]+ )?(?:(?:has|had|twice|again|still) )?"
    rf"(?:{_REFUSED}|fails|(?:finds|found) no|(?:can't|cannot|couldn't|doesn't|didn't) (?:find|read))"
    rf"|{_REFUSED} by t3)\b"
)
_GUARD: Final = re.compile(
    r"\b(?:wrongly|incorrectly|(?:hook|guard) by mistake|false (?:alarm|positive)|timeout|even though|despite|"
    r"(?:text|note|comment|name|message) (?:contains?|held|has) (?:the |that )?word|"
    r"(?:name[sd]|mentions?) (?:the |a )?(?:gate|script|file|command))\b"
)
_NOT_A_FAULT: Final = re.compile(
    r"\b(?:rightly|correctly|right to|my (?:own )?(?:mistake|slip)|not (?:a |an )?(?:false|wrong|broken)|"
    r"(?:test|spec|page|my)[ -]harness|nothing (?:is |was )?wrong|not because|never stale|"
    r"(?:is|was) (?:right|correct)|no false alarms?|my (?:own )?guard)\b"
)
_QUOTED: Final = re.compile(r""""[^"]*"|“[^“”]*”|(?<!\w)'[^']*'(?!\w)""")
_REPEATED: Final = re.compile(
    r"\b(?:hook|hint|harness|notice|warning|sensor) (?:says?|said|warns?|warned|reports?|reported|reads?)\b"
)
_OUR_HINT: Final = re.compile(
    r"\b(?:hook|harness|sensor|whisper)\b.{0,50}\b(?:hint|notice|warning|reminder|remark|advice|tip|"
    r"false (?:alarm|positive)|is wrong|is stale|misleading|is broken)\b"
)


def _tool(sentence: str, commands: Collection[str]) -> str:
    text = sentence.lower().replace("’", "'").replace("‘", "'").replace("`", "")
    hint = _HINT.search(text)
    if not hint and not any(
        word in text for word in ("t3", "steer", "guard", "link_issue")
    ):
        return ""
    # The tool's quoted diagnosis isn't the agent's judgement of the tool.
    own = _QUOTED.sub("", text.replace('"steer"', "steer").replace("'steer'", "steer"))
    if _NOT_A_FAULT.search(own) or own.startswith(("if ", "when ")):
        return ""
    if (
        ("t3" in own or "link_issue" in own)
        and _TICKET.search(own)
        and _NO_LINK.search(own)
    ):
        return "T3 ticket link"
    if _SEND.search(own):
        return "T3 message delivery"
    if _T3.search(own):
        return "T3"
    if (
        ("hook" in text or "guard" in text)
        and _GUARD.search(own)
        and (re.search(_REFUSED, own) or "set off" in own)
    ):
        return "command guard"
    if not hint:
        return ""
    fault = _FAULT.search(own)
    if (command := _COMMAND.search(text)) and command[1] in commands:
        if fault or _FAILED.search(own):
            return "harness " + command[1]
    if not fault:
        return ""
    if (
        (said := _REPEATED.search(own))
        and said.start() < fault.start()
        and not re.search(
            r"\b(?:but|yet|false|wrongly|incorrectly|which is (?:wrong|not true))\b",
            own[said.end() :],
        )
    ):
        return ""
    for name, subject in _SUBJECTS.items():
        if subject.search(text):
            return name + " hint"
    return "a hint of the harness" if _OUR_HINT.search(text) else ""


class Hit(NamedTuple):
    thread: str
    at: float
    tool: str
    quote: str


def complaints(
    thread: str, at: float, text: str, commands: Collection[str]
) -> Iterator[Hit]:
    """A refusal on its own doesn't say the guard was wrong. A message that didn't get through is itself a problem."""
    fenced = False
    for line in text.splitlines():
        line = line.strip()
        if line.startswith(("```", "~~~")):
            fenced = not fenced
        if fenced or not line or line.startswith((">", "```", "~~~")):
            continue
        for sentence in re.split(r"(?<=[.!?])\s+", line.replace("**", "")):
            quote = sentence.strip(" -*|")
            if not (tool := _tool(quote, commands)):
                continue
            if (
                len(quote) > desk.LETTERS
                or not quote.endswith((".", "!", "?"))
                or credential_text.NOTE.search(quote)
                or credential_text.find(quote)
                or "t3-thread://" in quote
            ):
                quote = ""
            yield Hit(thread, at, tool, quote)


# The message index starts with a thread, and the thread index with a project. Start at the small list of
# projects, never the log of events. Looking up yesterday's threads again also drops complaints of deleted ones.
_THREADS: Final = "orchestration_v2_projection_threads"
_MESSAGES: Final = "orchestration_v2_projection_messages"
_PROJECTS: Final = "projection_projects"
_COLUMNS: Final[dict[str, dict[str, str]]] = {
    _PROJECTS: dict.fromkeys(
        ("project_id", "title", "workspace_root", "deleted_at"), "TEXT"
    ),
    _THREADS: dict.fromkeys(
        ("thread_id", "project_id", "updated_at", "deleted_at", "payload_json"), "TEXT"
    ),
    _MESSAGES: dict.fromkeys(
        ("thread_id", "message_id", "role", "created_at", "payload_json"), "TEXT"
    )
    | {"streaming": "INTEGER"},
}
_INDEXES: Final = {
    _THREADS + "_project_updated_idx": ("project_id", "updated_at"),
    _MESSAGES + "_thread_created_idx": ("thread_id", "created_at", "message_id"),
}
_TREES: Final = f"""
    SELECT t.thread_id, CASE WHEN json_valid(t.payload_json) THEN
           coalesce(json_extract(t.payload_json, '$.lineage.rootThreadId'),
                    json_extract(t.payload_json, '$.lineage.parentThreadId'), t.thread_id) END
      FROM {_PROJECTS} p CROSS JOIN {_THREADS} t INDEXED BY {_THREADS}_project_updated_idx
     WHERE p.deleted_at IS NULL AND p.title COLLATE NOCASE NOT IN (?1, ?2)
       AND lower(rtrim(p.workspace_root, '/')) NOT GLOB '*/' || ?1
       AND lower(rtrim(p.workspace_root, '/')) NOT GLOB '*/' || ?2
       AND t.project_id = p.project_id AND t.updated_at >= ?3 AND t.deleted_at IS NULL
"""
# Only IDs from the covering index. Even a single busy thread can have more replies than fit in one batch.
_NEW: Final = f"""
    SELECT m.message_id
      FROM json_each(?1) k CROSS JOIN {_MESSAGES} m INDEXED BY {_MESSAGES}_thread_created_idx
     WHERE m.thread_id = k.value AND m.created_at >= ?2 AND m.created_at < ?3
       AND instr(m.message_id, '{history_rules.REASONING}') = 0
"""
_SAID: Final = f"""
    SELECT m.thread_id, m.created_at, m.message_id, m.streaming,
           CASE WHEN NOT m.streaming AND json_valid(m.payload_json) THEN json_extract(m.payload_json, '$.text') END
      FROM json_each(?1) k CROSS JOIN {_MESSAGES} m ON m.message_id = k.value
     WHERE m.created_at >= ?2 AND m.role = 'assistant'
"""


def utc(at: float) -> str:
    return (
        datetime.fromtimestamp(at, UTC)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


class Day(NamedTuple):
    at: float
    pending: list[str]
    roots: dict[str, str]
    hits: list[Hit]


def _ask(until: float, sql: str, *args: str) -> list[tuple[Any, ...]]:
    """Close each read before matching any words, so T3 can checkpoint its log between batches."""
    if time.monotonic() >= until:
        raise TimeoutError
    with t3_runs.table_reader(
        _COLUMNS,
        _INDEXES,
        functions=(
            "json_extract",
            "json_valid",
            "coalesce",
            "instr",
            "rtrim",
            "lower",
            "glob",
        ),
    ) as db:
        db.set_progress_handler(lambda: time.monotonic() >= until, 10_000)
        try:
            return db.execute(sql, args).fetchall()
        except sqlite3.OperationalError as exc:
            if getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_INTERRUPT:
                raise TimeoutError from None
            raise
        finally:
            db.set_progress_handler(None, 0)


def message_batches(
    threads_: Collection[str],
    pending: Collection[str],
    since: str,
    now: float,
    until: float,
) -> Iterator[str]:
    """IDs for each short read of new T3 messages. Include unfinished replies from the previous look."""
    new = (
        name
        for group in batched(threads_, _BATCH)
        for (name,) in _ask(until, _NEW, json.dumps(group), since, utc(now))
    )
    for batch in batched(chain(pending, new), _BATCH):
        yield json.dumps(batch)


def _read(old: Day, now: float, commands: Collection[str]) -> Day:
    until = time.monotonic() + _LIMIT_S
    start = utc(now - _DAY)
    since = utc(max(old.at, now - _DAY))
    # Only an earlier complaint or unfinished reply needs its thread checked again for deletion.
    earliest = start if old.hits or old.pending else since
    rows = _ask(until, _TREES, paths.APP, paths.APP + radar.MOVED, earliest)
    roots = {thread: root for thread, root in rows if isinstance(root, str) and root}
    hits = [one for one in old.hits if one.thread in roots]
    pending: list[str] = []
    for batch in message_batches(roots, old.pending, since, now, until):
        for thread, stamp, name, streaming, text in _ask(until, _SAID, batch, start):
            if time.monotonic() >= until:
                raise TimeoutError
            if thread not in roots:
                continue
            if streaming:
                pending.append(name)
            elif isinstance(text, str) and text:
                at = datetime.fromisoformat(stamp).timestamp()
                hits.extend(complaints(thread, at, text, commands))
    return Day(now, pending, {one.thread: roots[one.thread] for one in hits}, hits)


class Report(NamedTuple):
    at: float
    number: int
    last: float
    taken: float
    before: list[str]


def _line(
    machine: str, tool: str, hits: list[Hit], number: int, zone: tzinfo | None
) -> str:
    since = datetime.fromtimestamp(min(one.at for one in hits), UTC).astimezone(zone)
    who = "1 agent reports" if number == 1 else f"{number} agents report"
    name = "the " + tool if tool.endswith(" hint") or tool == "command guard" else tool
    head = f"On {machine}: {who} trouble with {name} since {since:%d %b %H:%M %Z}"
    quotes = (one for one in hits if one.quote)
    best = min(quotes, key=lambda one: (len(one.quote), -one.at), default=None)
    if best:
        when = datetime.fromtimestamp(best.at, zone)
        line = f"{head} — “{best.quote}” ({when:%H:%M})"
        if len(line) <= desk.LETTERS and not credential_text.find(line):
            return desk.clean(line, "the report")
    return head


def reports(
    day: Day,
    told: dict[str, Report],
    world: desk.World,
    sender: str,
    now: float,
    machine: str,
) -> dict[str, tuple[str, float]]:
    """Keep the time of a line that has only changed its count. The desk then shows it once, however often it changes."""
    groups = defaultdict[str, list[Hit]](list)
    for one in day.hits:
        groups[one.tool].append(one)
    for tool in told.keys() - groups.keys():
        del told[tool]
    zone = words.zone()
    lines: dict[str, tuple[str, float]] = {}
    for tool, hits in groups.items():
        roots = {day.roots[one.thread] for one in hits}
        number = len(roots)
        last = max(one.at for one in hits)
        old = told.get(tool)
        if old and min(one.at for one in hits) >= old.last + _DAY:
            # A machine can sleep through the end of one incident and the beginning of another.
            del told[tool]
            old = None
        if old and not old.taken:
            key = desk.key(sender, tool)
            if world.mark(key).over >= old.at:
                mark = world.mark(f"taken:{key}")
                taken = mark.first if mark.over >= old.at else now
                before = {day.roots[one.thread] for one in hits if one.at <= taken}
                old = old._replace(taken=taken, before=sorted(before.union(old.before)))
        if old and old.taken:
            new = {day.roots[one.thread] for one in hits if one.at > old.taken}
            if len(new.difference(old.before)) < _ENOUGH:
                told[tool] = old._replace(last=last)
                continue
            old = None
        if old is None and number < _ENOUGH:
            continue
        if old is None or number >= 2 * old.number:
            old = Report(now, number, last, 0, [])
        told[tool] = old._replace(last=last, before=sorted(roots))
        lines[tool] = _line(machine, tool, hits, number, zone), old.at
    return lines


def look(state: Path, now: float, commands: Collection[str]) -> str:
    """Called under the hourly lock. The reading position and the reports change in one transaction, after T3 is closed."""
    with migration_view.opened(desk.store(state)) as db:
        kept: migration_view.Row = (
            migration_view.kept(db, _NAME).get(_NAME, {}) if db else {}
        )
    here = threads.machine()
    if not here and not kept:
        return ""
    sender = desk.NOTICED + (here or kept["here"])
    hits = [Hit(*one) for one in kept.get("hits", ()) if one[1] > now - _DAY]
    day = Day(kept.get("at", 0), kept.get("pending", []), kept.get("roots", {}), hits)
    hour = kept.get("hour", False)
    why = ""
    try:
        if not here:
            raise HarnessError("t3_run_source_missing")
        since = max(day.at, now - 3600) if hour else day.at
        day = _read(day._replace(at=since), now, commands)
        hour = False
    except TimeoutError:
        # Don't retry an unaffordable first day forever. Next time give the newest hour the full budget.
        hour = hour or now - day.at > 3600
        why = "TimeoutError"
    except (HarnessError, sqlite3.Error, OSError, ValueError) as exc:
        # Never treat a partial day as a successful read. Still let old complaints expire.
        why = exc.code if isinstance(exc, HarnessError) else type(exc).__name__
    told = {name: Report(*one) for name, one in kept.get("told", {}).items()}
    lines: dict[str, tuple[str, float]] = {}
    lead = None
    changed = bool(kept.get("told"))
    if day.hits and here:
        world = desk.world(state, here)
        lead = who_hears.leads_part(state, "", world=world)
        if lead:
            machine = neighbours.name_here(state) or os.uname().nodename
            lines = reports(
                day, told, world, sender, now, threads.one_line(machine, 80)
            )
        own = [line for line in world.lines if line.sender == (here, sender)]
        previous = {line.unit: (line.text, line.at) for line in own}
        changed = (lead is not None or not world.trouble) and (
            lines != previous or any(line.lead != lead for line in own)
        )
    if not day.hits:
        told.clear()
    data = {**day._asdict(), "told": told, "here": here or kept["here"], "hour": hour}
    with desk.writing(state) as db:
        db.execute(
            "INSERT OR REPLACE INTO kept VALUES(?, ?, ?)",
            (_NAME, now, json.dumps(data)),
        )
        if changed:
            desk.reports(db, sender, lead, lines)
    if changed:
        desk.spread(state, now)
    return why
