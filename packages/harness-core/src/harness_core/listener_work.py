"""What the listener does behind its front: the parts that have something to say to an agent, in programs that have everything
loaded already.

A worker does one thing after the other and has the environment of whoever asks, as a hook of its own would have. So the code of
the parts needs to know nothing of the listener. From one question to the next it remembers only which thread a session is."""

import functools
import gc
import json
import os
import re
import resource
import signal
import socket
import sqlite3
import sys
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, NamedTuple, cast
from zoneinfo import ZoneInfo

from harness_core import needs, unsaid

type Row = dict[str, Any]

DEAR_SHARE: Final = 0.05
"""If our own checks take more than this part of a machine in an hour, whoever leads the harness hears of it."""
DEAR_WAIT_MS: Final = 200
"""And if an agent waits longer than this for them at each step."""
FEW: Final = 50
"""So many steps an hour needs before its number says anything."""
CUT_SHARE: Final = 0.1
"""If more than this part of the looks between two steps run out of time in an hour, whoever leads the harness hears of it."""
FRESH_AFTER: Final = 2_000
"""After so many questions a worker makes room for a new one, so nothing can pile up in it."""
LONG_MS: Final = 600_000
"""How far back a step can have begun if this agent has not been heard before."""

_EDITS: Final = frozenset(("Edit", "MultiEdit", "Write", "apply_patch"))
_BEHIND: Final = re.compile(r"\bbackground(?:ed)?\b.{0,40}\bID\b", re.S)
"""How Claude says that a command goes on in the background."""


class Ask(NamedTuple):
    provider: str
    event: str
    payload: Row
    state: Path
    spent: int
    """How long the step can have taken."""
    deadline: float
    later: list[Callable[[], str]]
    goes_on: bool = False
    """Whether this conversation still has what it was told before. Only the front knows that."""
    holds: Callable[[], bool] = lambda: False
    """Whoever asks waits for longer. Only at events that have time for that."""
    ready: Callable[[], None] = lambda: None
    """Whoever asks needn't wait any more."""
    cut: Callable[[str], object] = str
    """A look between two steps has run out of time at this part."""
    routed: bool = False


def calls(ask: Ask) -> Iterator[Row]:
    """Each call of a step, in the form in which a hook for a single tool gets it."""
    if ask.provider == "codex":
        yield ask.payload
        return
    rows: object = ask.payload.get("tool_calls")
    around = {k: v for k, v in ask.payload.items() if k != "tool_calls"}
    for row in cast(list[object], rows) if isinstance(rows, list) else ():
        if not isinstance(row, dict):
            continue
        call = cast(Row, row)
        said = call.get("tool_response")
        if call.get("tool_name") == "Bash":
            text = said if isinstance(said, str) else json.dumps(said)
            asked = call.get("tool_input")
            asked = cast(Row, asked) if isinstance(asked, dict) else {}
            on = asked.get("run_in_background") or _BEHIND.search(text[:300])
            said = {"stdout": text, "interrupted": False, "backgroundTaskId": bool(on)}
        yield {**around, **call, "hook_event_name": "PostToolUse", "tool_response": said, "duration_ms": ask.spent}  # fmt: skip


def edits(ask: Ask) -> list[Row]:
    """The calls of a step that have changed a file by its name. One that was refused has changed nothing."""
    return [call for call in calls(ask) if call.get("tool_name") in _EDITS and not str(call.get("tool_response")).startswith("<tool_use_error>")]  # fmt: skip


def _joined(texts: Iterable[str]) -> str:
    return "\n\n".join(filter(None, texts))


def _places(ask: Ask) -> str | Row:
    """Only before a launch or delegation: where it starts. No answer leaves the call alone. Gemini's engine may merge what it
    gets back into the call, so what stood there as `auto` has to be replaced by this machine."""
    from harness_core import paths, places, waiting

    thread = os.environ.get("T3CODE_THREAD_ID", "")
    payload = ask.payload
    acp = ask.provider == "antigravity"
    direct = False
    wrapped = str(payload.get("tool_name", "")).endswith("__" + waiting.CALLS)
    if acp or wrapped:
        name, args = waiting.asked(payload)
        if acp and name == f"mcp_t3-code_{places.DELEGATE}":
            name, direct = places.DELEGATE, True
        if name not in (places.LAUNCH, places.DELEGATE, places.BULK):
            return ""
        payload = {**payload, "tool_name": name, "tool_input": args}
    answer = places.decide(paths.resolve(), payload, thread, time.time(), ask.deadline)
    if not answer:
        return ""
    inside = answer["hookSpecificOutput"]
    if "updatedInput" in inside:
        if acp:
            updated = inside.pop("updatedInput")
            if direct:
                from harness_core import threads

                target = updated.get("target", {})
                if "environmentId" not in target and (here := threads.machine()):
                    updated = updated | {"target": target | {"environmentId": here}}
            answer.update(
                decision="allow",
                overwrite=updated if direct else {"arguments": updated},
            )
        else:
            if wrapped:
                outer: object = ask.payload.get("tool_input")
                if isinstance(outer, str):
                    outer = json.loads(outer)
                if not isinstance(outer, dict):
                    return ""
                inside["updatedInput"] = {
                    **cast(Row, outer),
                    "arguments": inside["updatedInput"],
                }
            if ask.provider == "codex":
                inside["permissionDecision"] = "allow"
    return answer


def _lessons(ask: Ask) -> str:
    """What our notes say to whoever has just got an order from another agent, or something to read."""
    from harness_core import paths, waiting
    from harness_core.memory import moments

    me = os.environ.get("T3CODE_THREAD_ID", "")
    inside = waiting._helper(ask.payload)  # pyright: ignore[reportPrivateUsage]
    if not me or inside:
        return ""
    return moments.come(paths.resolve(), ask.provider, ask.payload, me, ask.later)


def _captains(ask: Ask) -> str:
    from harness_core import desk, neighbours, task_names, threads, waiting, who_hears
    from harness_core.memory import moments

    me = os.environ.get("T3CODE_THREAD_ID", "")
    if not me or waiting._helper(ask.payload) or not neighbours.switched_on():  # pyright: ignore[reportPrivateUsage]
        return ""
    if not (folder := moments.folder(ask.payload)) or not (here := threads.machine()):
        return ""
    mine = here, me
    if not (world := desk.for_prompt(ask.state, mine)):
        return ""
    repos = world.roots.get(os.path.normpath(folder))
    if (
        not repos
        or world.now(mine) != mine
        or set(repos) != set(world.repos.get(mine, ()))
    ):
        return ""
    subjects = who_hears.subjects(world, mine, repos)
    if not subjects:
        return ""
    lines: list[str] = []
    for who, subject in sorted(
        subjects.items(), key=lambda item: (item[1].casefold(), item[0])
    ):
        name = threads.one_line(subject)
        title = world.titles[who][0]
        state = world.states[who]
        work = task_names.does(title.partition("·")[2])
        report = world.last_line.get(who)
        description = f" — {work}" if work else ""
        doing = ""
        if report and not report.ready and report.text and threads.follow(world.moves, report.sender) == who and not world.dealt(report):  # fmt: skip
            doing = f" Latest report “{threads.one_line(report.text)}”"
        destination = neighbours.send(*who, state, forward=True)
        lines.append(
            f"- {name}{description} ({threads.one_line(state)}).{doing} {destination}"
        )
    return "\n".join(lines)


def _owner_prompt(ask: Ask) -> bool:
    from harness_core import words
    from harness_core.memory import moments

    if ask.event != "SessionStart" and moments.asked(ask.payload):
        with unsaid.noted("captains"):
            return words.owner_prompt(os.environ["T3CODE_THREAD_ID"])
    return False


def _routed(ask: Ask, addresses: str) -> str:
    from harness_core import paths, rules_lead, said_once

    if not _owner_prompt(ask):
        return ""
    advice = rules_lead.at_event(
        paths.resolve(), ask.provider, "routed", os.environ["T3CODE_THREAD_ID"]
    )
    return _joined((said_once.once(advice), addresses))


def _picture(ask: Ask) -> str:
    from harness_core import neighbours, waiting, where_start
    from harness_core.memory import moments

    if waiting._helper(ask.payload) or not neighbours.switched_on():  # pyright: ignore[reportPrivateUsage]
        return ""
    if not (folder := moments.folder(ask.payload)):
        return ""
    who = str(ask.payload.get("session_id") or ask.payload.get("conversationId") or "")
    step = "PostTool" in ask.event or ask.payload.get("invocationNum")
    with suppress(*neighbours.broken()):
        if not step:
            return where_start.begins(Path(folder), who)
        text = where_start.later(Path(folder), who)
        return "" if text and _captains(ask) else text
    return ""


def _drawn(ask: Ask) -> str:
    """That there may be a new commit to make that of. Nobody waits for this."""
    from harness_core import neighbours, where_start
    from harness_core.memory import moments

    ask.ready()
    if neighbours.switched_on() and not ask.payload.get("invocationNum") and (folder := moments.folder(ask.payload)):  # fmt: skip
        with suppress(*neighbours.broken()):
            where_start.look(Path(folder))
    return ""


def _where(ask: Ask) -> str:
    """The places in the program that an order is about, or that a message names itself, for whoever has just got it."""
    from harness_core import neighbours, waiting, where_order

    me = os.environ.get("T3CODE_THREAD_ID", "")
    if waiting._helper(ask.payload):  # pyright: ignore[reportPrivateUsage]
        return ""
    with suppress(*neighbours.broken(), LookupError):
        return where_order.said(ask.payload, me)
    return ""


def _waiting(ask: Ask) -> str:
    """What the owner and others have said meanwhile, and all else that a thread reads between two steps."""
    from harness_core import waiting

    step = ask.provider == "codex" and ask.event == "PostToolUse"
    event = waiting.STEP if step else ask.event
    return waiting.at_event(event, ask.payload, ask.state, ask.later, ask.cut)


def _notices(ask: Ask) -> str:
    return _joined(read() for read in ask.later)


def _sent(ask: Ask) -> str:
    """What becomes of a message that this step has sent and T3 has queued."""
    from harness_core import waiting

    return "\n".join(filter(None, (waiting.after_sent(call, ask.state) for call in calls(ask))))  # fmt: skip


def _kept(ask: Ask) -> str:
    """That one is kept that did not get through."""
    from harness_core import kept_messages

    return kept_messages.after_sent(calls(ask), ask.state)


def _same(ask: Ask) -> str:
    """That somebody else changes the same file, and what an edit has made worse."""
    from harness_core import radar

    if ask.provider == "antigravity":
        return radar.acp_context(ask.event, ask.payload, ask.state / "radar")
    return _joined(radar.context("PostToolUse", call, ask.state / "radar") for call in edits(ask))  # fmt: skip


def _thread(ask: Ask) -> str:
    from harness_core import waiting

    if waiting._helper(ask.payload):  # pyright: ignore[reportPrivateUsage]
        return ""
    return os.environ.get("T3CODE_THREAD_ID", "")


def _written(ask: Ask) -> str:
    from harness_core import inbox, paths, radar, rules_lead, rules_source

    if ask.provider == "antigravity":
        data = ask.payload
        if radar.tool_failed(data) or radar.tool_failed(
            {"tool_response": data.get("toolResponse")}
        ):
            return ""
        folder = data.get("cwd") or data["workspacePaths"][0]
        changed = radar.edited_paths(inbox.guard_input(data, True, Path(folder)))
    else:
        changed = [
            one
            for call in edits(ask)
            if not radar.tool_failed(call)
            for one in radar.edited_paths(call)
        ]
    if not changed:
        return ""
    config = paths.resolve()
    advice = rules_lead.at_event(config, ask.provider, "edit", _thread(ask))
    return _joined((rules_source.by_hand(config, changed), advice))


def _leads(ask: Ask) -> str:
    """The rules for whoever leads others, to them alone. In the middle of a turn only as they begin their first helper. Gemini
    asks before each call of its model, and who leads is looked up once a turn, as for the others."""
    from harness_core import paths, rules_lead, waiting

    if ask.event == "PreInvocation" and ask.payload.get("invocationNum"):
        return ""
    if not (me := _thread(ask)):
        return ""
    step = "ToolUse" in ask.event or ask.event == "PostToolBatch"
    its = [ask.payload] if ask.event == "PreToolUse" else calls(ask) if step else ()
    begins = any(rules_lead.begins(waiting.asked(call)[0]) for call in its)
    if step and not begins:
        return ""
    return rules_lead.text(paths.resolve(), me, begins, provider=ask.provider)


def _slow(ask: Ask) -> str:
    """What can become slow with much data: in what was just written, or in what the person asks for."""
    from harness_core import scale

    if ask.provider == "antigravity":
        return scale.acp_context(ask.event, ask.payload, ask.state / "scale")
    if ask.event == "UserPromptSubmit":
        return scale.context(ask.event, ask.payload, ask.state / "scale")
    return _joined(scale.context("PostToolUse", call, ask.state / "scale") for call in edits(ask))  # fmt: skip


def _migrations(ask: Ask) -> str:
    """All numbers for whoever has a migration in hand, and at a turn what has become red for this thread."""
    from harness_core import migration_view

    return migration_view.at_event(ask.event, ask.payload, ask.state)


def _commits(ask: Ask) -> str:
    """That there may be a new commit, at each turn. It never says anything here."""
    from harness_core import shared_wake

    shared_wake.at_event(ask.state)
    return ""


def _others(ask: Ask) -> str:
    """What is new about threads that change the same things. What has changed something is noted for them: an edit with the
    folder of its file, and a shell command with its own folder, because it can have changed anything."""
    from harness_core import neighbours

    if "tool_calls" not in ask.payload:
        tells = (ask.provider, ask.event) != ("antigravity", "PostToolUse")
        return neighbours.at_event(ask.payload, ask.state, tells)
    changed = {str(call["tool_input"].get("file_path")).rpartition("/")[0]: call for call in edits(ask) if isinstance(call.get("tool_input"), dict)}  # fmt: skip
    changed |= {"": call for call in calls(ask) if call.get("tool_name") == "Bash"}
    around = {k: v for k, v in ask.payload.items() if k != "tool_calls"}
    asks = [*changed.values()] or [{**around, "tool_name": "Read"}]
    return _joined(neighbours.at_event(call, ask.state) for call in asks)


def _faults(ask: Ask) -> str:
    """The known faults in the files that this step has changed or opened."""
    from harness_core import older_told

    used, changed = (json.dumps([call.get("tool_input") for call in its]) for its in (calls(ask), edits(ask)))  # fmt: skip
    return older_told.at_file(ask.state, Path(str(ask.payload.get("cwd") or "/")), used, changed)  # fmt: skip


def _point(ask: Ask) -> str | Row:
    """The last commit, for the time after a summary, and that this is a good moment for one if the context is long."""
    from harness_core import compact

    return compact.after_step(calls(ask), ask.state / "compact") or ""


def _tickets(ask: Ask) -> str:
    """Where a ticket that was just opened may belong."""
    from harness_core import compact

    now = datetime.now(UTC).timestamp()
    return _joined(compact.opened(call, now) for call in calls(ask))


_own: tuple[tuple[int, int], Row] = ((0, 0), {})


def _set(ask: Ask) -> Row:
    """`[listener]` of host.toml: what only this machine wants. It is read again when the file has changed."""
    global _own
    from harness_core import host, paths

    config = paths.resolve()
    try:
        info = config.host_toml.stat()
    except FileNotFoundError:
        return {}
    if _own[0] != (now := (info.st_mtime_ns, info.st_size)):
        found: object = host.settings(config).get("listener")
        _own = now, cast(Row, found) if isinstance(found, dict) else {}
    return _own[1]


def _commands(ask: Ask) -> str:
    """CPU spent by the agent's own completed commands, separate from the checks."""
    from harness_core import listener_cpu

    return listener_cpu.at_event(ask.state, ask.payload, ask.event, _set(ask))


def _checks(ask: Ask) -> Row | str:
    from harness_core import listener_checks

    if sys.platform == "linux":
        return {"checks": listener_checks.requests(ask, _set(ask))}
    return ""


def _leftovers(ask: Ask) -> str:
    """What the commands of this step have left running. Another program of this machine stops it."""
    from harness_core import host, leftovers, paths

    program: object = _set(ask).get("leftovers")
    if not isinstance(program, list) or not any(call.get("tool_name") == "Bash" for call in calls(ask)):  # fmt: skip
        return ""
    config = paths.resolve()
    argv = [str(host.place(config, one)) if str(one).startswith("~/") else str(one) for one in cast(list[str], program)]  # fmt: skip
    named = (ask.payload.get("session_id"), ask.payload.get("agent_id"))
    session, agent = (one if isinstance(one, str) else "" for one in named)
    return leftovers.after_step(session, agent, argv)


def _clock(ask: Ask) -> str:
    """The time, once after each step, in the zone that this machine names."""
    if not isinstance(zone := _set(ask).get("clock"), str):
        return ""
    now = datetime.now(ZoneInfo(zone))
    utc = now.astimezone(UTC)
    day = "" if utc.date() == now.date() else f"{utc:%Y-%m-%d} "
    return f"now {now:%H:%M:%S %Z %Y-%m-%d} ({day}{utc:%H:%M:%S}Z)"


def _tested(ask: Ask) -> str:
    """How this project is tested, for whoever begins there. Whoever goes on has worked in it already."""
    from harness_core.errors import HarnessError

    folder = ask.payload.get("cwd") or (ask.payload.get("workspacePaths") or [""])[0]
    if ask.routed or ask.goes_on or ask.payload.get("source") in ("resume", "compact") or not isinstance(folder, str) or not folder:  # fmt: skip
        return ""
    with suppress(HarnessError, OSError):
        return needs.told(Path(folder), ask.provider)
    return ""


def _begins(ask: Ask) -> str:
    """What a session should know at its start. Git has half of the time, so the rest is said also if it doesn't answer. Of one that
    goes on only what is new gets out of here (`said_once`), and the migrations wait until it has one in hand. An installer that
    ended too early has left something out, so that comes first. What a model has learned ends before the day on which it works,
    and without the year it searches for what was new then."""
    from harness_core import installation, paths, radar
    from harness_core.leak import repository

    with suppress(Exception):
        installation.finish(paths.resolve())
    year = f"In a web search, name the year: {time.gmtime().tm_year}."
    with repository.within(radar.START_S / 2):
        says = radar.acp_context if ask.provider == "antigravity" else radar.context
        brief = says(ask.event, ask.payload, ask.state / "radar", goes_on=ask.goes_on)
        brief = "\n".join(filter(None, (brief, _tested(ask), year)))
        if ask.provider == "antigravity" or ask.payload.get("source") != "compact":
            return brief
        from harness_core import compact

        own = compact.own_work(ask.state, agent=ask.payload.get("agent_id"))
        return _joined((own, brief))


def _summary(ask: Ask) -> str | Row:
    """Before a summary what has to stand in it, after it where the work stood, and then the advice to make one begins anew."""
    from harness_core import compact

    if (ask.state / "compact/disabled").exists():
        return ""
    return compact.handle(ask.event, ask.payload, ask.state / "compact", compact.SOFT, compact.STRIDE, []) or ""  # fmt: skip


def _ended(ask: Ask) -> str:
    """The other machines hear that this turn is over. It never says anything here."""
    from harness_core import handed, neighbours, waiting

    me = os.environ.get("T3CODE_THREAD_ID", "")
    inside = waiting._helper(ask.payload)  # pyright: ignore[reportPrivateUsage]
    if me and not inside and neighbours.switched_on():
        handed.turn_over(ask.state, time.time())
    return ""


def _read(ask: Ask) -> str | Row:
    """Whether the message waits for something that the agent could do itself, or leaves open what the person wrote last."""
    from harness_core import neighbours, reader, waiting

    me = os.environ.get("T3CODE_THREAD_ID", "")
    inside = waiting._helper(ask.payload)  # pyright: ignore[reportPrivateUsage]
    said = ""
    if me and not inside and neighbours.switched_on():
        said = reader.at_end(ask.provider, ask.payload, ask.state, me, ask.deadline, ask.holds, ask.ready)  # fmt: skip
    if said:
        return {"go_on": True, "hookSpecificOutput": {"additionalContext": said}}
    ask.ready()
    return ""


def _released(ask: Ask) -> str:
    """What a session has claimed is free again after its end."""
    from harness_core import radar

    return radar.context(ask.event, ask.payload, ask.state / "radar")


def _dear(ask: Ask) -> str:
    """Once an hour: whether our own checks cost so much here that somebody feels it. One line on one desk, at most once a day."""
    from harness_core import listener_cost, neighbours, who_hears

    rows = [*listener_cost.cost(ask.state).items()][-2:-1]
    told = listener_cost.folder(ask.state) / "told"
    ms, waited, steps = listener_cost.per_step([row for _, row in rows])
    if steps < FEW:
        return ""
    share = ms * steps / 3_600_000 / (os.cpu_count() or 1)
    if share <= DEAR_SHARE and waited <= DEAR_WAIT_MS:
        if told.exists():
            who_hears.matter(ask.state, "listener", "OUR CHECKS", "")
        return ""
    with suppress(FileNotFoundError):
        if time.time() - told.stat().st_mtime < 86_400:
            return ""
    parts = sorted(rows[0][1]["parts"].items(), key=lambda one: -one[1][1])
    most = f", most of it in `{parts[0][0]}`" if parts else ""
    at = neighbours.name_here(ask.state) or os.uname().nodename
    why = f"On {at} our own checks take {share:.1%} of the machine{most}, and an agent waits {waited / 1000:.2f} s for them at each step. More than {DEAR_SHARE:.0%} or {DEAR_WAIT_MS / 1000} s is too much. See: harness listener"  # fmt: skip
    who_hears.matter(ask.state, "listener", "OUR CHECKS", why)
    told.touch(0o600)
    return ""


def _cut_off(ask: Ask) -> str:
    """Once an hour: whether many looks between two steps run out of time here. One line on one desk until they don't."""
    from harness_core import listener_cost, neighbours, who_hears

    hours = [listener_cost.looks(row) for row in [*listener_cost.cost(ask.state).values()][-2:-1]]  # fmt: skip
    looks, cuts = hours[0] if hours else (0, {})
    why, at = "", neighbours.name_here(ask.state) or os.uname().nodename
    if looks >= FEW and sum(cuts.values()) > looks * CUT_SHARE:
        why = f"On {at} more than a tenth of the looks between two steps run out of time, most of them at `{max(cuts, key=cuts.__getitem__)}`. What has come for a thread there reaches it later. See: harness listener"  # fmt: skip
    who_hears.matter(ask.state, "listener-cut", "OUR CHECKS", why)
    return ""


def _unheard(ask: Ask) -> str:
    """Once an hour: whether a thread works here and its steps don't reach us. One line on one desk until they do."""
    from harness_core import neighbours, waiting, who_hears
    from harness_core.errors import HarnessError

    with suppress(OSError, sqlite3.Error, HarnessError):
        on, why = " and ".join(sorted(waiting.unheard(ask.state))), ""
        if on:
            at = neighbours.name_here(ask.state) or os.uname().nodename
            why = f"On {at} threads on {on} have worked for a quarter of an hour and more, and none of their steps has reached us. So they hear nothing of what waits for them. On {at}, `harness doctor` says what their hooks lack"
        who_hears.matter(ask.state, "listener-reach", "OUR CHECKS", why)
    return ""


def _known(ask: Ask) -> str:
    """Once an hour: what our own programs know to be broken. The doctor takes seconds, so it has a process of its own."""
    from harness_core import migration_view

    migration_view.away("from harness_cli.hourly import tell; tell()")
    return ""


def _unread(ask: Ask) -> str:
    """Once an hour: messages of this machine that nobody reads, for the desk of whoever leads there."""
    from harness_core import waiting

    waiting.unread(ask.state, time.time())
    return ""


def _improves(ask: Ask) -> str:
    """Once an hour: what of our own texts changes nothing, over all machines."""
    from harness_core import improve, paths

    improve.look(paths.resolve(), time.time())
    return ""


def _begun(ask: Ask) -> str:
    """Once an hour: with how much the conversations begin that are new. It reads the head of each, so it has a process of its own."""
    from harness_core import migration_view

    migration_view.away("from harness_core.starts import away; away()")
    return ""


def _all_drawn(ask: Ask) -> str:
    """Once an hour: the pictures of all projects of this machine that have a new commit."""
    from harness_core import migration_view

    migration_view.away("from harness_core.where_start import everywhere; everywhere()", idle=True)  # fmt: skip
    return ""


def _began(ask: Ask) -> str:
    """Once an hour: whom the picture of the program has reached, and how much somebody searched in their first steps."""
    from harness_core import migration_view

    migration_view.away("from harness_core.numbers.began import away; away()", idle=True)  # fmt: skip
    return ""


type Part = tuple[str, Callable[[Ask], str | Row]]
# The clock goes first. A late clock is discarded.
_NEXT: Final = (("clock", _clock), ("checks", _checks), ("waiting", _waiting))
_SAME: Final = ("same file", _same)
_RULES: Final = ("rules", _written)
# It takes 1 ms and `_waiting` 30, and after 12 the agent goes on.
_STEP: Final = (_NEXT[0], _RULES, _SAME, *_NEXT[1:])
_CAPTAINS: Final = ("captains", _captains)
_PROMPT: Final = (
    _NEXT[0],
    ("lessons", _lessons),
    _CAPTAINS,
    *_NEXT[1:],
    ("leads", _leads),
)
_CHANGES: Final = (
    ("migrations", _migrations),
    ("others", _others),
    ("faults", _faults),
    ("scale", _slow),
)
_TURN: Final = (
    ("scale", _slow),
    ("commits", _commits),
    ("migrations", _migrations),
    ("others", _others),
    ("notices", _notices),
    ("picture", _picture),
    ("where", _where),
    ("drawn", _drawn),
)
"""`where` takes longest and nobody waits for it, so nothing that is said stands behind it."""
_BEGIN: Final = (
    ("leads", _leads),
    _CAPTAINS,
    ("checks", _checks),
    ("begins", _begins),
    ("commits", _commits),
    ("migrations", _migrations),
    ("others", _others),
    ("picture", _picture),
    ("drawn", _drawn),
)
_END: Final = (("checks", _checks), ("turn ended", _ended))
_STOP: Final = (_END[0], ("reader", _read), _END[1])
"""Claude may go on because of the reader, and then its turn has not ended."""
_LAST: Final = (*_END, ("reader", _read))
PARTS: Final[Mapping[str, Mapping[str, tuple[Part, ...]]]] = {
    "claude": {
        "PreToolUse": (("places", _places),),
        "PostToolBatch": (
            *_STEP,
            ("commands", _commands),
            ("sent", _sent),
            ("kept", _kept),
            ("leads", _leads),
            *_CHANGES,
            ("picture", _picture),
            ("compact", _point),
            ("tickets", _tickets),
            ("leftovers", _leftovers),
            ("notices", _notices),
        ),
        "UserPromptSubmit": (*_PROMPT, ("commands", _commands), *_TURN),
        "SessionStart": (
            _BEGIN[0],
            ("commands", _commands),
            ("compact", _summary),
            *_BEGIN[1:],
        ),
        "Stop": _STOP,
        "StopFailure": _END,
        "SessionEnd": (("released", _released),),
        "PreCompact": (("compact", _summary),),
        "PostCompact": (("compact", _summary),),
    },
    "codex": {
        "PostToolUse": (
            *_STEP,
            ("sent", _sent),
            ("leads", _leads),
            *_CHANGES,
            ("picture", _picture),
            ("notices", _notices),
        ),
        "UserPromptSubmit": (*_PROMPT, *_TURN),
        "SessionStart": _BEGIN,
        "Stop": _LAST,
        "PreToolUse": (("places", _places),),
        "SessionEnd": (("released", _released),),
    },
    "antigravity": {
        "PreInvocation": (
            ("lessons", _lessons),
            _CAPTAINS,
            _SAME,
            ("checks", _checks),
            ("waiting", _waiting),
            ("leads", _leads),
            *_TURN,
        ),
        "PostToolUse": (_RULES, ("checks", _checks), _SAME, *_CHANGES),
        "SessionStart": _BEGIN,
        "Stop": _LAST,
        "PreToolUse": (
            ("places", _places),
            ("leads", _leads),
        ),
    },
    "": {
        "Hour": (
            ("dear", _dear),
            ("cut off", _cut_off),
            ("unheard", _unheard),
            ("known", _known),
            ("unread", _unread),
            ("starts", _begun),
            ("drawn", _all_drawn),
            ("began", _began),
            ("improve", _improves),
        )
    },
}
"""What is said at each event, the most important first. A new part goes in here, and what it needs of a project into `needs.NEEDS`.
Gemini says nothing after a tool of T3, so what a call there is about comes with the next step."""
if without := {name for events in PARTS.values() for parts in events.values() for name, _ in parts} - needs.NEEDS.keys():  # fmt: skip
    raise RuntimeError(f"needs.NEEDS has no line for {', '.join(sorted(without))}")


def load() -> None:
    """Everything of ours, once. A new release writes over these files, and nothing may be read from them after that."""
    from harness_core import neighbours, neighbours_list, paths, stays
    from harness_core.memory import moments

    stays.load()
    config = paths.resolve()
    moments.warm(config)
    if neighbours.store(config.state).is_file():
        with unsaid.noted("captains"), neighbours.writing(config.state, 0.1) as db:
            neighbours_list.keep_roles(db, time.time())


def _forgets() -> list[Callable[[], None]]:
    """What the code keeps for the short life of a hook. Here it would grow old, so it goes after each question."""
    return [
        one.cache_clear
        for name, module in [*sys.modules.items()]
        if name.startswith("harness_core.")
        for one in vars(module).values()
        if isinstance(one, functools._lru_cache_wrapper)  # pyright: ignore[reportPrivateUsage]
    ]


def _spent() -> float:
    """Processor of this program and of what it has started and waited for, in milliseconds."""
    its = resource.getrusage(resource.RUSAGE_CHILDREN)
    return (time.process_time() + its.ru_utime + its.ru_stime) * 1000


def _apart(said: str | Row) -> tuple[str, Row]:
    """The text for the agent, which is put together with those of the others, and all else of an answer."""
    if isinstance(said, str):
        return said, {}
    inside = {**cast(Row, said.get("hookSpecificOutput") or {})}
    text = inside.pop("additionalContext", "")
    inside.pop("hookEventName", None)
    return text, {**said, "hookSpecificOutput": inside}


_NAMED: Final[dict[str, str]] = {}
"""The T3 thread of each session of Codex that this worker has met. It never changes."""


def _names(event: str, payload: Row) -> None:
    """T3 runs all its Codex threads in one program, so nothing in its environment says which of them asks. T3 itself knows, and
    without that nobody would tell the thread what waits for it, or its lead that its turn has ended.

    The end of a session is left alone: T3 ends one after each turn, and what the thread holds stays its own. Without T3 it is a
    Codex at a terminal."""
    from harness_core import t3_runs
    from harness_core.errors import HarnessError

    session = payload.get("session_id")
    if event == "SessionEnd" or os.environ.get("T3CODE_THREAD_ID") or not isinstance(session, str):  # fmt: skip
        return
    if session not in _NAMED:
        with suppress(OSError, sqlite3.Error, HarnessError):
            if thread := t3_runs.thread_of("codex", session):
                _NAMED[session] = thread
    if thread := _NAMED.get(session):
        os.environ["T3CODE_THREAD_ID"] = thread


def _fits(name: str, ask: Ask) -> bool:
    """Whether the project of this conversation has what the part needs, or this step has it in hand. Gemini hears of a step
    only with its next one, and that names no file any more."""
    if not needs.NEEDS.get(name) or ask.payload.get("invocationNum"):
        return True
    folder = ask.payload.get("cwd") or (ask.payload.get("workspacePaths") or [""])[0]
    step = json.dumps([call.get("tool_input") for call in calls(ask)] + [ask.payload.get("toolCall")]) if "Tool" in ask.event else ""  # fmt: skip
    return not isinstance(folder, str) or not folder or needs.fits(name, Path(folder), step)  # fmt: skip


def _does(head: Row, body: bytes, says: Callable[[Row], None]) -> None:
    from harness_core import paths

    for name, value in head["env"].items():
        if value:
            os.environ[name] = value
        else:
            os.environ.pop(name, None)
    said_: object = json.loads(body)
    payload = cast(Row, said_) if isinstance(said_, dict) else {}
    since = head.get("since")
    spent = LONG_MS if since is None else min(int(since * 1000), LONG_MS)
    provider, event = head["provider"], head["event"]
    if provider == "codex":
        _names(event, payload)

    def holds() -> bool:
        if may := head.get("reads", False):
            says({"holds": True})
        return may

    def cut(at: str) -> None:
        says({"cut": at})

    ask = Ask(
        provider,
        event,
        payload,
        paths.resolve().state,
        spent,
        head.get("deadline", float("inf")),
        [],
        head.get("goes_on", False),
        holds,
        lambda: says({"ready": True}),
        cut,
    )
    for name, part in PARTS.get(provider, {}).get(event, ()):
        if part is _captains and payload.get("invocationNum"):
            continue
        if ask.routed and part in (_picture, _where, _drawn, _slow):
            continue
        if part is _notices and not ask.later:
            continue
        began, said = _spent(), cast("str | Row", "")
        with unsaid.noted(name):
            said = part(ask) if _fits(name, ask) else ""
        if part is _checks:
            if said:
                says(
                    {"part": name, "ms": round(_spent() - began, 3), **cast(Row, said)}
                )
            continue
        text, more = _apart(said)
        if part is _captains:
            ask = ask._replace(routed=bool(text))
            more["routed"] = ask.routed
            if ask.routed:
                text = _routed(ask, text)
        row: Row = {"part": name, "said": text, "more": more}
        says({**row, "ms": round(_spent() - began, 3)})
        if (
            part is _captains
            and event != "SessionStart"
            and time.monotonic() >= ask.deadline
        ):
            ask.ready()
        if more.get("go_on"):
            break
    if tried := head.get("looks"):
        from harness_core import improve

        began = _spent()
        did, failed = improve.seen(tried, calls(ask))
        says({"part": "tried", "ms": round(_spent() - began, 3), "did": did, "failed": failed})  # fmt: skip


def _work(line: socket.socket) -> None:
    """Answers one question after the other. Once the front has ended nobody is left to hear it, so it ends as well. What it has started
    and nobody waits for is taken off the list of processes after each question."""
    from harness_core import files

    def says(row: Row | int) -> None:
        """If the front has ended, nobody is left to hear it."""
        try:
            line.sendall(json.dumps(row).encode() + b"\n")
        except OSError:
            os._exit(0)

    forgets, before = _forgets(), _spent()
    says(os.getpid())
    with files.reuse_readers(), line.makefile("rb") as asks:
        for n, row in enumerate(asks, 1):
            head: Row = json.loads(row)
            with unsaid.noted(head["event"]):
                _does(head, asks.read(head["n"]), says)
            for forget in forgets:
                forget()
            with suppress(ChildProcessError):
                while (ended := os.wait4(-1, os.WNOHANG))[0]:
                    cost = ended[2].ru_utime + ended[2].ru_stime
                    says({"part": "background", "ms": round(cost * 1000, 3)})
            now = _spent()
            goes = n >= FRESH_AFTER
            says({"end": round(now - before, 3), "goes": goes})
            if goes:
                return
            before = now


def nurse(line: socket.socket) -> None:
    """Loads everything once, and then only makes workers of itself. The front closes the line, and all of them end. Its workers
    have no other parent, and nobody asks how they ended."""
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    load()
    gc.collect()
    gc.freeze()
    signal.signal(signal.SIGCHLD, signal.SIG_IGN)
    while True:
        said, given, _, _ = socket.recv_fds(line, 1, 1)
        if not said:
            return
        if os.fork():
            os.close(given[0])
            continue
        try:
            line.close()
            signal.signal(signal.SIGCHLD, signal.SIG_DFL)
            os.setsid()
            _work(socket.socket(fileno=given[0]))
        except BaseException as exc:
            print(f"A worker ended ({type(exc).__name__}).", file=sys.stderr)
        finally:
            os._exit(0)
