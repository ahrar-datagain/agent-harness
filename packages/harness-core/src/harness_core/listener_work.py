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

from harness_core import claim_scope, needs, skill_advice, unsaid
from harness_core.migration_view import Reads

type Row = dict[str, Any]

DEAR_SHARE: Final = 0.05
DEAR_WAIT_MS: Final = 200
FEW: Final = 50
CUT_SHARE: Final = 0.1
FRESH_AFTER: Final = 2_000
LONG_MS: Final = 600_000

_EDITS: Final = frozenset(("Edit", "MultiEdit", "Write", "apply_patch"))
_BEHIND: Final = re.compile(r"\bbackground(?:ed)?\b.{0,40}\bID\b", re.S)


class Ask(NamedTuple):
    provider: str
    event: str
    payload: Row
    state: Path
    spent: int
    deadline: float
    later: list[Callable[[], str]]
    skills: skill_advice.Request
    goes_on: bool = False
    ready: Callable[[], None] = lambda: None
    cut: Callable[[str, Row], object] | None = None
    routed: bool = False
    map_if_slow: Callable[[str], None] | None = None
    same_batch: Callable[[str, int], bool] | None = None
    claims_progress: Callable[[int], None] | None = None


def calls(ask: Ask, *, original: bool = False) -> Iterator[Row]:
    yield from _calls(ask.provider, ask.payload, ask.spent, original)


def _calls(provider: str, payload: Row, spent: int, original: bool) -> Iterator[Row]:
    if provider == "codex":
        yield payload
        return
    rows: object = payload.get("tool_calls")
    around = {k: v for k, v in payload.items() if k != "tool_calls"}
    for row in cast(list[object], rows) if isinstance(rows, list) else ():
        if not isinstance(row, dict):
            continue
        call = cast(Row, row)
        said = call.get("tool_response")
        if not original and call.get("tool_name") == "Bash":
            text = said if isinstance(said, str) else json.dumps(said)
            asked = call.get("tool_input")
            asked = cast(Row, asked) if isinstance(asked, dict) else {}
            on = asked.get("run_in_background") or _BEHIND.search(text[:300])
            said = {"stdout": text, "interrupted": False, "backgroundTaskId": bool(on)}
        yield {**around, **call, "hook_event_name": "PostToolUse", "tool_response": said, "duration_ms": spent}


def edit_calls(provider: str, body: bytes) -> list[Row]:
    try:
        raw: object = json.loads(body)
    except ValueError:
        return []
    if not isinstance(raw, dict):
        return []
    payload = cast(Row, raw)
    if provider == "antigravity":
        call = payload.get("toolCall")
        if not isinstance(call, dict):
            return []
        tool = cast(Row, call)
        if tool.get("name") == "run_command":
            return []
        return [{"cwd": payload.get("cwd"), "tool_name": tool.get("name"), "tool_input": tool.get("args")}]
    return [call for call in _calls(provider, payload, 0, True) if call.get("tool_name") in _EDITS]


def claim_origins(provider: str, body: bytes, bound: claim_scope.Bound | None = None) -> claim_scope.Marks:
    from harness_core import radar

    return radar.edit_origins(edit_calls(provider, body), bound)


def edits(ask: Ask) -> list[Row]:
    return [call for call in calls(ask) if call.get("tool_name") in _EDITS and not str(call.get("tool_response")).startswith("<tool_use_error>")]


def _joined(texts: Iterable[str]) -> str:
    return "\n\n".join(filter(None, texts))


def _self_tag(ask: Ask, call: Row) -> bool:
    from harness_core import threads

    parent = call.get("delegatedFrom")
    message = call.get("message")
    key = call.get("clientRequestId", "")
    if (
        not isinstance(parent, dict)
        or call.get("notifyOnCompletion") is not True
        or not isinstance(message, str)
        or not message.strip()
        or "workflowRun" in call
        or not isinstance(key, str)
        or ("clientRequestId" in call and not key.strip())
        or key.lstrip().startswith("delegate:")
    ):
        return False
    parent = cast(Row, parent)
    if parent.keys() != {"threadId", "environmentId", "title"} or not isinstance(parent["title"], str) or not parent["title"].strip():
        return False
    thread = _thread(ask)
    if not thread.strip() or thread.startswith("thread:subagent:") or parent["threadId"] != thread:
        return False
    here = threads.machine()
    return bool(here and parent["environmentId"] == here)


def _assigns(call: Row) -> bool:
    title = str(call.get("title", "")).partition(" · ")[0].strip().casefold()
    return call.get("role") != "research" or title in ("captain", "writer", "reviewer")


def _places(ask: Ask) -> str | Row:
    from harness_core import paths, places, rules_source, waiting

    thread = os.environ.get("T3CODE_THREAD_ID", "")
    payload = ask.payload
    acp = ask.provider == "antigravity"
    native = waiting.given(payload.get("toolCall")) if acp else {}
    tool = str(native.get("name") if acp else payload.get("tool_name"))
    args = native.get("args") if acp else payload.get("tool_input")
    lazy = acp and tool == "call_mcp_tool"
    proxy: Row | None = None
    if lazy:
        envelope = waiting.given(args)
        if envelope.get("ServerName") != "t3-code" or envelope.get("ToolName") != waiting.CALLS or not isinstance(envelope.get("Arguments"), dict):
            return ""
        proxy = envelope["Arguments"]
    elif (acp and tool == f"mcp_t3-code_{waiting.CALLS}") or (not acp and re.fullmatch(r"mcp__t3[-_]code__tool_call", tool)):
        proxy = waiting.given(args)

    if proxy is not None:
        name = proxy.get("name")
        if name not in (places.LAUNCH, places.DELEGATE, places.BULK):
            return ""
        args = proxy.get("arguments")
        payload = {**payload, "tool_name": name, "tool_input": waiting.given(args)}
    elif acp:
        if tool != f"mcp_t3-code_{places.DELEGATE}":
            return ""
        name = places.DELEGATE
        payload = {**payload, "tool_name": name, "tool_input": waiting.given(args)}
    else:
        name = tool.rsplit("__", 1)[-1] if re.fullmatch(places.MATCHER, tool) else ""
    visible = name == places.LAUNCH and isinstance(args, dict) and _self_tag(ask, cast(Row, args))
    if lazy and not visible:
        return ""
    config = paths.resolve()
    answer = places.decide(config, payload, thread, time.time(), ask.deadline)
    if not acp and name == places.DELEGATE and isinstance(args, dict) and _assigns(cast(Row, args)):
        with unsaid.noted("rules"):
            if advice := rules_source.startup(config):
                answer = answer or {"hookSpecificOutput": {}}
                context = answer["hookSpecificOutput"]
                context["additionalContext"] = _joined((advice, context.get("additionalContext", "")))
    if not answer and not visible:
        return ""
    answer = answer or {"hookSpecificOutput": {}}
    inside = answer["hookSpecificOutput"]
    if visible:
        updated = dict(inside.get("updatedInput", args))
        updated.pop("delegatedFrom", None)
        inside["updatedInput"] = updated
    if "updatedInput" in inside:
        if acp:
            updated = inside.pop("updatedInput")
            if proxy is None:
                from harness_core import threads

                target = updated.get("target", {})
                if "environmentId" not in target and (here := threads.machine()):
                    updated = updated | {"target": target | {"environmentId": here}}
                overwrite = updated
            elif lazy:
                overwrite = {"Arguments": proxy | {"arguments": updated}}
            else:
                overwrite = {"arguments": updated}
            answer.update(decision="allow", overwrite=overwrite)
        else:
            if proxy is not None:
                inside["updatedInput"] = proxy | {"arguments": inside["updatedInput"]}
            if ask.provider == "codex":
                inside["permissionDecision"] = "allow"
    return answer


def _caller(ask: Ask) -> str:
    from harness_core import neighbours

    return _thread(ask) if neighbours.switched_on() else ""


def _has_captains(ask: Ask) -> bool:
    from harness_core import desk, threads, where_order, who_hears

    if not (me := _caller(ask)) or not (folder := where_order.folder(ask.payload)) or not (here := threads.machine()):
        return False
    mine = here, me
    if not (world := desk.for_prompt(ask.state, mine)):
        return False
    repos = world.roots.get(os.path.normpath(folder))
    if not repos or world.now(mine) != mine or set(repos) != set(world.repos.get(mine, ())):
        return False
    return bool(who_hears.subjects(world, mine, repos))


def _captains(ask: Ask) -> str:
    from harness_core import captains, threads, where_order, where_start, words

    if not (me := _caller(ask)) or not (folder := where_order.folder(ask.payload)) or not (here := threads.machine()):
        return ""
    start = ask.event == "SessionStart"
    prompt = where_order.asked(ask.payload)
    compact = start and ask.payload.get("source") == "compact"
    if compact or (not start and prompt.strip()):
        owner = words.owner_prompt(me, None if compact else prompt)
        if owner:
            message, text = owner
            if ask.map_if_slow:
                ask.map_if_slow("")
                with unsaid.noted("picture"):
                    if _fits("picture", ask) and (picture := where_start.said(Path(folder))):
                        ask.map_if_slow(picture)
            return captains.request(ask.state, (here, me), text, message, folder, provider=ask.provider)
    return captains.assigned(ask.state, (here, me), folder) if start else ""


def _launch(call: Row) -> bool:
    from harness_core import places, waiting

    name = call.get("tool_name") or waiting.given(call.get("toolCall")).get("name")
    if name in ("mcp__t3_code__tool_call", "mcp__t3-code__tool_call", "mcp_t3-code_tool_call"):
        return waiting.asked(call)[0] == places.LAUNCH
    return isinstance(name, str) and bool(re.fullmatch(places.MATCHER, name)) and name.endswith(places.LAUNCH)


def _receipt(ask: Ask) -> str:
    from harness_core import threads

    batch = (ask.payload,) if ask.provider == "antigravity" else calls(ask)
    if (launches := [call for call in batch if _launch(call)]) and (me := _caller(ask)) and (here := threads.machine()):
        from harness_core import captains

        captains.receipt(ask.state, (here, me), launches)
    return ""


def _picture(ask: Ask) -> str:
    from harness_core import neighbours, waiting, where_order, where_start

    if waiting._helper(ask.payload) or not neighbours.switched_on():  # pyright: ignore[reportPrivateUsage]
        return ""
    if not (folder := where_order.folder(ask.payload)):
        return ""
    who = str(ask.payload.get("session_id") or ask.payload.get("conversationId") or "")
    step = "PostTool" in ask.event or ask.payload.get("invocationNum")
    with suppress(*neighbours.broken()):
        if not step:
            return where_start.begins(Path(folder), who)
        text = where_start.later(Path(folder), who)
        return "" if text and _has_captains(ask) else text
    return ""


def _drawn(ask: Ask) -> str:
    from harness_core import neighbours, where_order, where_start

    ask.ready()
    if neighbours.switched_on() and not ask.payload.get("invocationNum") and (folder := where_order.folder(ask.payload)):
        with suppress(*neighbours.broken()):
            where_start.look(Path(folder))
    return ""


def _where(ask: Ask) -> str:
    from harness_core import neighbours, waiting, where_order

    me = os.environ.get("T3CODE_THREAD_ID", "")
    if waiting._helper(ask.payload):  # pyright: ignore[reportPrivateUsage]
        return ""
    with suppress(*neighbours.broken(), LookupError):
        return where_order.said(ask.payload, me)
    return ""


def _waiting(ask: Ask) -> str:
    from harness_core import waiting

    step = ask.provider == "codex" and ask.event == "PostToolUse"
    event = waiting.STEP if step else ask.event
    return waiting.at_event(event, ask.payload, ask.state, ask.later, timed_cut=ask.cut)


def _notices(ask: Ask) -> Row:
    from harness_core import migration_view

    found: list[tuple[str, Reads]] = []
    for look in ask.later:
        with migration_view.reads_later() as reads:
            if said := look():
                found.append((said, reads))
    return {"found": found}


def _sent(ask: Ask) -> str:
    from harness_core import waiting

    return "\n".join(filter(None, (waiting.after_sent(call, ask.state) for call in calls(ask))))


def _kept(ask: Ask) -> str:
    from harness_core import kept_messages

    return kept_messages.after_sent(calls(ask), ask.state)


def _same(ask: Ask) -> str:
    from harness_core import radar

    if ask.provider == "antigravity":
        return radar.acp_context(ask.event, ask.payload, ask.state / "radar")
    changed = edits(ask)
    if len(changed) > 1:
        return radar.edit_batch(changed, ask.same_batch, ask.claims_progress)
    return _joined(radar.context("PostToolUse", call, ask.state / "radar") for call in changed)


def _thread(ask: Ask) -> str:
    from harness_core import waiting

    if waiting._helper(ask.payload):  # pyright: ignore[reportPrivateUsage]
        return ""
    return os.environ.get("T3CODE_THREAD_ID", "")


def _written(ask: Ask) -> str:
    from harness_core import inbox, paths, radar, rules_lead, rules_source, said_once, where_order

    data = ask.payload
    if ask.event in ("UserPromptSubmit", "PreInvocation", "SessionStart"):
        ask.skills.prompt(data, _thread(ask))
        return ""
    changed: list[str] = []
    if ask.provider == "antigravity":
        if radar.tool_failed(data):
            return ""
        tool = data["toolCall"]
        if tool["name"] in ("write_file", "edit_file"):
            changed = radar.edited_paths(inbox.guard_input(data, True, Path(where_order.folder(data))))
        result = data.get("result", data.get("toolResponse", data.get("tool_response")))
        ask.skills.tool(tool["name"], tool["args"], changed, result)
    else:
        for call in calls(ask, original=True):
            response = call.get("tool_response")
            if radar.tool_failed(call) or isinstance(response, str) and response.startswith("<tool_use_error>"):
                continue
            names = radar.edited_paths(call)
            changed.extend(names)
            if isinstance(given := call.get("tool_input"), dict):
                ask.skills.tool(call["tool_name"], cast(Row, given), names, response)
    if not changed:
        return ""
    files = dict.fromkeys(changed)
    warnings = [
        f"{said_once.EVERY}{issue['message']} {issue['next']}" for name in files if name.endswith(".md") and (issue := rules_source.too_long(Path(name)))
    ]
    advice = rules_lead.at_event(paths.resolve(), ask.provider, "edit", _thread(ask))
    return _joined((rules_source.by_hand(ask.state, files), *warnings, advice))


def _leads(ask: Ask) -> str:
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


def _migrations(ask: Ask) -> str:
    from harness_core import migration_view

    return migration_view.at_event(ask.event, ask.payload, ask.state)


def _commits(ask: Ask) -> str:
    from harness_core import shared_wake

    shared_wake.at_event(ask.state)
    return ""


def _others(ask: Ask) -> str:
    from harness_core import neighbours

    if "tool_calls" not in ask.payload:
        tells = (ask.provider, ask.event) != ("antigravity", "PostToolUse")
        return neighbours.at_event(ask.payload, ask.state, tells)
    changed = {str(call["tool_input"].get("file_path")).rpartition("/")[0]: call for call in edits(ask) if isinstance(call.get("tool_input"), dict)}
    changed |= {"": call for call in calls(ask) if call.get("tool_name") == "Bash"}
    around = {k: v for k, v in ask.payload.items() if k != "tool_calls"}
    asks = [*changed.values()] or [{**around, "tool_name": "Read"}]
    return _joined(neighbours.at_event(call, ask.state) for call in asks)


def _faults(ask: Ask) -> str:
    from harness_core import older_told

    used, changed = (json.dumps([call.get("tool_input") for call in its]) for its in (calls(ask), edits(ask)))
    return older_told.at_file(ask.state, Path(str(ask.payload.get("cwd") or "/")), used, changed)


def _point(ask: Ask) -> str | Row:
    from harness_core import compact

    return compact.after_step(calls(ask), ask.state / "compact") or ""


def _tickets(ask: Ask) -> str:
    from harness_core import compact

    now = datetime.now(UTC).timestamp()
    return _joined(compact.opened(call, now) for call in calls(ask))


_own: tuple[tuple[int, int], Row] = ((0, 0), {})


def _set(ask: Ask) -> Row:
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
    from harness_core import listener_cpu

    return listener_cpu.at_event(ask.state, ask.payload, ask.event, _set(ask))


def _checks(ask: Ask) -> Row | str:
    from harness_core import listener_checks

    if sys.platform == "linux":
        return {"checks": listener_checks.requests(ask, _set(ask))}
    return ""


def _leftovers(ask: Ask) -> str:
    from harness_core import host, leftovers, paths

    program: object = _set(ask).get("leftovers")
    if not isinstance(program, list) or not any(call.get("tool_name") == "Bash" for call in calls(ask)):
        return ""
    config = paths.resolve()
    argv = [str(host.place(config, one)) if str(one).startswith("~/") else str(one) for one in cast(list[str], program)]
    named = (ask.payload.get("session_id"), ask.payload.get("agent_id"))
    session, agent = (one if isinstance(one, str) else "" for one in named)
    return leftovers.after_step(session, agent, argv)


def _clock(ask: Ask) -> str:
    if not isinstance(zone := _set(ask).get("clock"), str):
        return ""
    now = datetime.now(ZoneInfo(zone))
    utc = now.astimezone(UTC)
    day = "" if utc.date() == now.date() else f"{utc:%Y-%m-%d} "
    return f"now {now:%H:%M:%S %Z %Y-%m-%d} ({day}{utc:%H:%M:%S}Z)"


def _tested(ask: Ask) -> str:
    from harness_core.errors import HarnessError

    folder = ask.payload.get("cwd") or (ask.payload.get("workspacePaths") or [""])[0]
    if ask.routed or ask.goes_on or ask.payload.get("source") in ("resume", "compact") or not isinstance(folder, str) or not folder:
        return ""
    with suppress(HarnessError, OSError):
        return needs.told(Path(folder), ask.provider)
    return ""


def _begins(ask: Ask) -> str:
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
    from harness_core import compact

    if (ask.state / "compact/disabled").exists():
        return ""
    return compact.handle(ask.event, ask.payload, ask.state / "compact", compact.SOFT, compact.STRIDE, []) or ""


def _ended(ask: Ask) -> str:
    from harness_core import handed, neighbours, waiting

    me = os.environ.get("T3CODE_THREAD_ID", "")
    inside = waiting._helper(ask.payload)  # pyright: ignore[reportPrivateUsage]
    if me and not inside and neighbours.switched_on():
        handed.turn_over(ask.state, time.time())
    return ""


def _released(ask: Ask) -> str:
    from harness_core import radar

    return radar.context(ask.event, ask.payload, ask.state / "radar")


def _dear(ask: Ask) -> str:
    from harness_core import listener_cost, neighbours, who_hears

    rows = [*listener_cost.cost(ask.state).items()][-2:-1]
    told = listener_cost.folder(ask.state) / "told"
    ms, waited, steps = listener_cost.per_step([row for _, row in rows])
    share = ms * steps / 3_600_000 / (os.cpu_count() or 1)
    if steps > 0 and share <= DEAR_SHARE and waited <= DEAR_WAIT_MS:
        if told.exists():
            who_hears.matter(ask.state, "listener", "OUR CHECKS", "")
        return ""
    if steps < FEW:
        return ""
    with suppress(FileNotFoundError):
        if time.time() - told.stat().st_mtime < 86_400:
            return ""
    parts = sorted(rows[0][1]["parts"].items(), key=lambda one: -one[1][1])
    most = f", most of it in `{parts[0][0]}`" if parts else ""
    at = neighbours.name_here(ask.state) or os.uname().nodename
    why = f"On {at} our own checks take {share:.1%} of the machine{most}, and an agent waits {waited / 1000:.2f} s for them at each step. More than {DEAR_SHARE:.0%} or {DEAR_WAIT_MS / 1000} s is too much. See: harness listener"
    who_hears.matter(ask.state, "listener", "OUR CHECKS", why)
    told.touch(0o600)
    return ""


def _cut_off(ask: Ask) -> str:
    from harness_core import listener_cost, neighbours, who_hears

    hours = [*listener_cost.cost(ask.state).values()][-2:-1]
    looks, cuts = listener_cost.looks(hours[0]) if hours else (0, {})
    why, at = "", neighbours.name_here(ask.state) or os.uname().nodename
    if looks >= FEW and sum(cuts.values()) > looks * CUT_SHARE:
        why = (
            f"On {at} more than a tenth of the looks between two steps run out of time. "
            f"{listener_cost.cut_summary(hours[0])}. What has come for a thread there reaches it later. See: harness listener"
        )
    who_hears.matter(ask.state, "listener-cut", "OUR CHECKS", why)
    return ""


def _unheard(ask: Ask) -> str:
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
    from harness_core import migration_view

    migration_view.away("from harness_cli.hourly import tell; tell()")
    return ""


def _unread(ask: Ask) -> str:
    from harness_core import waiting

    waiting.unread(ask.state, time.time())
    return ""


def _improves(ask: Ask) -> str:
    from harness_core import improve, paths

    improve.look(paths.resolve(), time.time())
    return ""


def _begun(ask: Ask) -> str:
    from harness_core import migration_view

    migration_view.away("from harness_core.starts import away; away()")
    return ""


def _all_drawn(ask: Ask) -> str:
    from harness_core import migration_view

    migration_view.away("from harness_core.where_start import everywhere; everywhere()", idle=True)
    return ""


def _began(ask: Ask) -> str:
    from harness_core import migration_view

    migration_view.away("from harness_core.numbers.began import away; away()", idle=True)
    return ""


type Part = tuple[str, Callable[[Ask], str | Row]]
_NEXT: Final = (("clock", _clock), ("checks", _checks), ("waiting", _waiting))
_SAME: Final = ("same file", _same)
_RULES: Final = ("rules", _written)
_STEP: Final = (_NEXT[0], _RULES, _SAME, *_NEXT[1:])
_CAPTAINS: Final = ("captains", _captains)
_RECEIPT: Final = ("captains", _receipt)
_PROMPT: Final = (
    _NEXT[0],
    _RULES,
    _CAPTAINS,
    *_NEXT[1:],
    ("leads", _leads),
)
_CHANGES: Final = (
    ("migrations", _migrations),
    ("others", _others),
    ("faults", _faults),
)
_TURN: Final = (
    ("commits", _commits),
    ("migrations", _migrations),
    ("others", _others),
    ("notices", _notices),
    ("picture", _picture),
    ("where", _where),
    ("drawn", _drawn),
)
_BEGIN: Final = (
    ("leads", _leads),
    _RULES,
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
PARTS: Final[Mapping[str, Mapping[str, tuple[Part, ...]]]] = {
    "claude": {
        "PreToolUse": (("places", _places),),
        "PostToolBatch": (
            _RECEIPT,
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
        "Stop": _END,
        "StopFailure": _END,
        "SessionEnd": (("released", _released),),
        "PreCompact": (("compact", _summary),),
        "PostCompact": (("compact", _summary),),
    },
    "codex": {
        "PostToolUse": (
            _RECEIPT,
            *_STEP,
            ("sent", _sent),
            ("leads", _leads),
            *_CHANGES,
            ("picture", _picture),
            ("notices", _notices),
        ),
        "UserPromptSubmit": (*_PROMPT, *_TURN),
        "SessionStart": _BEGIN,
        "Stop": _END,
        "PreToolUse": (("places", _places),),
        "SessionEnd": (("released", _released),),
    },
    "antigravity": {
        "PreInvocation": (
            _RULES,
            _CAPTAINS,
            _SAME,
            ("checks", _checks),
            ("waiting", _waiting),
            ("leads", _leads),
            *_TURN,
        ),
        "PostToolUse": (_RULES, ("checks", _checks), _SAME, *_CHANGES),
        "SessionStart": _BEGIN,
        "Stop": _END,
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
if without := {name for events in PARTS.values() for parts in events.values() for name, _ in parts} - needs.NEEDS.keys():
    raise RuntimeError(f"needs.NEEDS has no line for {', '.join(sorted(without))}")


def load() -> None:
    from harness_core import neighbours, neighbours_list, paths, stays

    stays.load()
    config = paths.resolve()
    skill_advice.load(config.home)
    if neighbours.store(config.state).is_file():
        with unsaid.noted("captains"), neighbours.writing(config.state, 0.1) as db:
            neighbours_list.keep_roles(db, time.time())


def _forgets() -> list[Callable[[], None]]:
    return [
        one.cache_clear
        for name, module in [*sys.modules.items()]
        if name.startswith("harness_core.")
        for one in vars(module).values()
        if isinstance(one, functools._lru_cache_wrapper)  # pyright: ignore[reportPrivateUsage]
    ]


def _spent() -> float:
    its = resource.getrusage(resource.RUSAGE_CHILDREN)
    return (time.process_time() + its.ru_utime + its.ru_stime) * 1000


def _apart(said: str | Row) -> tuple[str, Row]:
    if isinstance(said, str):
        return said, {}
    inside = {**cast(Row, said.get("hookSpecificOutput") or {})}
    text = inside.pop("additionalContext", "")
    inside.pop("hookEventName", None)
    return text, {**said, "hookSpecificOutput": inside}


_NAMED: Final[dict[str, str]] = {}


def _names(event: str, payload: Row) -> None:
    from harness_core import t3_runs
    from harness_core.errors import HarnessError

    session = payload.get("session_id")
    if event == "SessionEnd" or os.environ.get("T3CODE_THREAD_ID") or not isinstance(session, str):
        return
    if event == "SessionStart" and payload.get("source") == "compact":
        _NAMED.pop(session, None)
    if session not in _NAMED:
        with suppress(OSError, sqlite3.Error, HarnessError):
            if thread := t3_runs.thread_of("codex", session):
                _NAMED[session] = thread
    if thread := _NAMED.get(session):
        os.environ["T3CODE_THREAD_ID"] = thread


def _fits(name: str, ask: Ask) -> bool:
    if not needs.NEEDS.get(name) or ask.payload.get("invocationNum"):
        return True
    folder = ask.payload.get("cwd") or (ask.payload.get("workspacePaths") or [""])[0]
    step = json.dumps([call.get("tool_input") for call in calls(ask)] + [ask.payload.get("toolCall")]) if "Tool" in ask.event else ""
    return not isinstance(folder, str) or not folder or needs.fits(name, Path(folder), step)


def _does(head: Row, body: bytes, says: Callable[[Row], None], hears: Callable[[], bytes]) -> None:
    with claim_scope.received(head.get("claim_origins") or {}, head.get("claim_began", 0)):
        _dispatch(head, body, says, hears)


def _dispatch(head: Row, body: bytes, says: Callable[[Row], None], hears: Callable[[], bytes]) -> None:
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

    def cut(at: str, timing: Row) -> None:
        says({"cut": at, "timing": timing})

    def map_if_slow(text: str) -> None:
        says({"map_if_slow": text})

    def same_batch(key: str, began: int) -> bool:
        if began:
            says({"editing": key, "began": began})
            return False
        says({"same_batch": key})
        return hears() == b"1\n"

    def progress(n: int) -> None:
        says({"claims_progress": n})

    def notes() -> None:
        from harness_core import desk, migration_view

        says({"went": True})
        if went := json.loads(hears()):
            migration_view.note_read(went)
            desk.spread(ask.state, time.time())

    ask = Ask(
        provider,
        event,
        payload,
        paths.resolve().state,
        spent,
        head.get("deadline", float("inf")),
        [],
        skill_advice.Request(head.get("skills", ())),
        head.get("goes_on", False),
        lambda: says({"ready": True}),
        cut,
        map_if_slow=map_if_slow if event in ("UserPromptSubmit", "PreInvocation") else None,
        same_batch=same_batch if provider == "claude" and event == "PostToolBatch" and os.environ.get("T3CODE_THREAD_ID") else None,
        claims_progress=progress,
    )
    if remaining := head.get("remaining_claims"):
        from harness_core import radar

        at = _spent()
        with unsaid.noted("remaining claims"):
            answer = radar.edit_batch(edits(ask), resume=tuple(remaining))
            says({"part": _SAME[0], "ms": round(_spent() - at, 3), "said": answer, "more": {}})
        return
    parts = PARTS.get(provider, {}).get(event, ())
    if provider == "antigravity" and event == "PostToolUse":
        from harness_core import waiting

        if waiting.given(payload.get("toolCall")).get("name") == "mcp_t3-code_tool_call":
            parts = (_RECEIPT,)
    for name, part in parts:
        if part is _captains and payload.get("invocationNum"):
            continue
        if ask.routed and part in (_picture, _where, _drawn):
            continue
        if part is _notices and not ask.later and not head.get("news"):
            continue
        began, said, saved = _spent(), cast("str | Row", ""), False
        with unsaid.noted(name):
            if part is _notices and head.get("news"):
                notes()
            if _fits(name, ask):
                said = part(ask)
                saved = part is _same
        if part in (_checks, _notices):
            if said:
                says({"part": name, "ms": round(_spent() - began, 3), **cast(Row, said)})
            continue
        text, more = _apart(said)
        if part is _captains:
            with unsaid.noted(name):
                ask = ask._replace(routed=bool(text) or _has_captains(ask))
            more["routed"] = ask.routed
        row: Row = {"part": name, "said": text, "more": more}
        if part is _same and ask.same_batch:
            row["claims_saved"] = saved
        says({**row, "ms": round(_spent() - began, 3)})
        if part is _written:
            if ask.skills.need or ask.skills.read or ask.skills.results:
                began = _spent()
                with unsaid.noted("skills"):
                    for key, page in ask.skills.pages(paths.resolve().home).items():
                        says(
                            {
                                "part": "skills",
                                "page": key,
                                "said": page,
                                "more": {},
                                "ms": round(_spent() - began, 3),
                            }
                        )
                        began = _spent()
            if provider == "antigravity" and event == "PostToolUse" and payload.get("toolCall", {}).get("name") == "run_command":
                break
        if part is _captains and event != "SessionStart" and time.monotonic() >= ask.deadline:
            ask.ready()
    if ask.later:
        with unsaid.noted("notices"):
            notes()
    if tried := head.get("looks"):
        from harness_core import improve

        began = _spent()
        did, failed = improve.seen(tried, calls(ask))
        says({"part": "tried", "ms": round(_spent() - began, 3), "did": did, "failed": failed})


def _work(line: socket.socket) -> None:
    from harness_core import files

    def says(row: Row | int) -> None:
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
                _does(head, asks.read(head["n"]), says, asks.readline)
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
