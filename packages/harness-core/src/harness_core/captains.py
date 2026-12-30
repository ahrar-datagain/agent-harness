import json
import os
import re
import time
from collections.abc import Iterable, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any, Final, cast

from harness_core import desk, leading, migration_view, neighbours, places, radar, t3_runs, task_names, threads, waiting, who_hears, words
from harness_core.threads import Address

type Row = dict[str, Any]

_SUBJECT: Final = "<short subject>"
_KEY: Final = re.compile("work-[0-9a-f]{16}")
_LIMITS: Final = "Only for authorized work. Honor stops, opt-outs, plan limits and model choices. Answer short questions here."


def _writers(subject: str, key: str) -> str:
    return (
        f"You are the captain for {threads.one_line(subject)}. {_LIMITS}\n"
        "Use a visible writer per new piece. Keep follow-ups in the same thread.\n"
        f'`t3_thread_launch(title="WRITER · {threads.one_line(subject)} · <piece, model, effort and reason>", message=<assignment and limits>, '
        f'notifyOnCompletion=true, clientRequestId="{key}-<piece>")`. '
        "For review outside the desk, start a fresh independent REVIEWER with its own key. Check T3 first. Retry only a confirmed non-start with the same key."
    )


def _inactive(world: desk.World, captains: set[Address]) -> set[Address]:
    resting = {who for who in captains if world.rests(who)}
    if not resting:
        return resting
    resting.difference_update(threads.follow(world.moves, word.writer) for word in world.words)
    for who, state in world.states.items():
        if not resting:
            break
        if state not in desk.WORKS and state != "queued":
            continue
        lead = who_hears.leads(world, who)
        if lead and lead in resting and not set(world.repos.get(who, ())).isdisjoint(world.repos.get(lead, ())):
            resting.remove(lead)
    return resting


def _visible(world: desk.World, me: Address, repos: set[str], folder: str) -> desk.World | None:
    mine = set(world.repos.get(me, ()))
    if not folder or not mine or not mine.issubset(repos):
        return None
    if (known := world.roots.get(os.path.normpath(folder))) and set(known) != mine:
        return None
    captains = {who for who, (title, _) in world.titles.items() if title.casefold().startswith("captain · ") and not repos.isdisjoint(world.repos.get(who, ()))}
    local = {who for who in captains if who[0] == me[0]}
    lead = who_hears.leads(world, me) if me in captains else None
    check = lead if lead and lead[0] == me[0] else me
    locations = words.places_of({me[1], check[1], *(who[1] for who in local)}, desk.HOOK_S)
    own = locations.get(me[1])
    if not own or own.gone or own.child or not own.project or not own.folder or os.path.realpath(own.folder) != os.path.realpath(folder):
        return None
    if not (parent := locations.get(check[1])) or parent.gone or parent.child or parent.project != own.project:
        return None
    hidden = _inactive(world, captains)
    hidden.update(captains.intersection(getattr(world, "children", ())))
    for who in local:
        place = locations.get(who[1])
        if not place or place.gone != (who not in world.states):
            return None
        if place.child or place.project != own.project:
            hidden.add(who)
    if me in hidden:
        return None
    if not hidden:
        return world
    return replace(world, titles={who: data for who, data in world.titles.items() if who not in hidden}, known=None)


def assigned(state: Path, me: Address, folder: str) -> str:
    title, sender = desk.about(me)
    if not sender or sender == desk.NOBODY or not title.casefold().startswith("captain · "):
        return ""
    local = sender[0] == me[0]
    world = desk.world(state, me[0], desk.HOOK_S, prompt=sender[1] if local else me[1])
    if local:
        repos = leading.project(world, sender, child=me, prompt=True)
        actor = world.now(sender)
        if actor != sender and (
            actor[0] != me[0]
            or sender in world.moves
            or sender in world.moving
            or sender in world.queue_held
            or world.led.get(me) != sender
            or who_hears.leads(world, me) != actor
        ):
            return ""
    else:
        repos = leading.project(world, me, prompt=True)
        actor = me
    if not (world := _visible(world, me, repos, folder)):
        return ""
    subject = who_hears.subject_name(title.partition(" · ")[2])
    role = leading.assignment(world, actor, repos, subject)
    if not subject or not role or role.captain != me or role.lead != world.now(sender):
        return ""
    return _writers(subject, desk.key(*me))


def _listed(world: desk.World, subjects: dict[Address, str], key: str) -> list[str]:
    lines: list[str] = []
    reports = world.last_line.copy()
    for (who, _), line in world.newest.items():
        if line.reported and not line.note and (who not in reports or line.updated > reports[who].updated):
            reports[who] = line
    for who, subject in sorted(subjects.items(), key=lambda item: (item[1].casefold(), item[0])):
        name = threads.one_line(subject)
        title = world.titles[who][0]
        state = world.states[who]
        work = task_names.does(title.partition("·")[2])
        report = reports.get(who)
        description = f" — {work}" if work else ""
        doing = ""
        if report and threads.follow(world.moves, report.sender) == who and not world.dealt(report):
            if latest := report.progress if report.ready else report.text:
                doing = f" Latest report {neighbours.since(world.at - (report.updated or report.when))} ago “{threads.one_line(latest)}”"
        destination = neighbours.send(*who, state, forward=True, request_id=key)
        lines.append(f"- {name}{description} ({threads.one_line(state)}).{doing} {destination}")
    return lines


def request(state: Path, me: Address, prompt: str, message_id: str, folder: str, *, provider: str = "") -> str:
    if not message_id or not prompt.strip() or not folder:
        return ""
    world = desk.world(state, me[0], desk.HOOK_S, prompt=me[1])
    repos = leading.project(world, me, prompt=True)
    if not (world := _visible(world, me, repos, folder)):
        return ""
    key = "work-" + desk.key("\t".join(me), message_id)
    with migration_view.opened(desk.store(state), desk.HOOK_S) as db:
        if db and db.execute("SELECT 1 FROM desk_told WHERE thread = ? AND what = ?", (me[1], key)).fetchone():
            return ""
    role = leading.assignment(world, me, repos, "")
    if role and role.captain == me:
        subject = who_hears.subjects(world, role.lead, repos).get(me)
        return _writers(subject, key) if subject else ""
    subjects = who_hears.subjects(world, me, repos)
    if role and role.first and role.captain:
        subjects[role.captain] = who_hears.subject_name(world.titles[role.captain][0].partition(" · ")[2])
    if not (role := leading.assignment(world, me, repos, _SUBJECT)) or role.lead != me:
        return ""
    unavailable, unclear = who_hears.unavailable(world, me, repos, subjects)
    if unclear and not subjects and not unavailable:
        return ""
    lines = [f"{_LIMITS} Hand off once. Check T3 before retrying. Repeat the same call and key only after confirmed non-delivery."]
    if provider:
        from harness_core import paths, rules_lead, said_once

        if advice := rules_lead.at_event(paths.resolve(), provider, "routed", me[1]):
            lines.insert(0, said_once.once(advice))
    if subjects:
        lines.append("Send an existing subject to its captain now. The captain directs the writers.")
        lines.extend(_listed(world, subjects, key))
    if unavailable:
        lines.append("Do not message, reopen or replace the following captains. Only a different, unassigned subject can have a new captain.")
        lines.extend(f"- {threads.one_line(subject)} ({status})." for subject, status in sorted(unavailable.items()))
    if unclear:
        return "\n".join([*lines, "A captain is unavailable or ownership is unclear. Check the subject before starting anyone else."])
    lines.append(
        "For a new subject only, start one visible captain here. Use a neutral work title. "
        f'`t3_thread_launch(title="CAPTAIN · {_SUBJECT} · <work, model, effort and reason>", message=<owner’s exact words and limits>, '
        f'notifyOnCompletion=true, clientRequestId="{key}")`'
    )
    return "\n".join(lines)


_THREADS: Final = "orchestration_v2_projection_threads"
_RUNS: Final = "orchestration_v2_projection_runs"
_COLUMNS: Final[dict[str, Mapping[str, str]]] = {
    _THREADS: dict.fromkeys(("thread_id", "project_id", "title", "payload_json"), "TEXT"),
    _RUNS: {**dict.fromkeys(("run_id", "thread_id", "status"), "TEXT"), "ordinal": "INTEGER"},
}
_STARTED: Final = f"""
    SELECT t.thread_id, t.title, t.project_id, r.run_id
      FROM json_each(?1) k CROSS JOIN {_RUNS} r ON r.run_id = k.value
      JOIN {_THREADS} t ON t.thread_id = r.thread_id
      JOIN {_THREADS} p ON p.thread_id = ?2 AND p.project_id = t.project_id
     WHERE r.ordinal = 1 AND r.status IN ('queued','preparing','starting','running','waiting','completed')
       AND {threads.OPEN_THREAD}
       AND json_extract(t.payload_json, '$.creationSource') = 'mcp'
       AND json_extract(t.payload_json, '$.createdBy') = 'agent'
       AND json_extract(t.payload_json, '$.lineage.parentThreadId') IS NULL
       AND json_extract(t.payload_json, '$.delegatedFrom') IS NULL
       AND json_extract(t.payload_json, '$.handoff') IS NULL
"""


def _launch_result(call: Row) -> Row:
    fields = ("threadId", "projectId", "runId")
    values = [call.get(name) for name in ("tool_response", "toolResponse", "result")]
    result: Row = {}
    for _ in range(5):
        nested: list[object] = []
        for value in values:
            if isinstance(value, str) and value.lstrip().startswith(("{", "[")):
                try:
                    value = json.loads(value)
                except ValueError, RecursionError:
                    continue
            if radar.tool_failed({"tool_response": value}):
                return {}
            if isinstance(value, list):
                nested.extend(cast(list[object], value))
            elif isinstance(value, dict):
                row = cast(Row, value)
                if row.get("isError") or row.get("status") in ("error", "failed", "cancelled", "interrupted", "rolled_back"):
                    return {}
                if all(name in row for name in fields):
                    if result and any(row[name] != result[name] for name in fields):
                        return {}
                    result = row
                else:
                    nested.extend(row[name] for name in ("structuredContent", "result", "content", "text") if name in row)
        if not nested:
            return result
        values = nested
    return {}


def _launched(me: Address, calls: Iterable[Row]) -> dict[str, tuple[str, str]]:
    found: dict[str, tuple[str, str, str, str]] = {}
    for call in calls:
        name, args = waiting.asked(call)
        if name != places.LAUNCH and not (re.fullmatch(places.MATCHER, name) and name.endswith(places.LAUNCH)):
            continue
        if radar.tool_failed(call) or call.get("isError") or args.get("environmentId", me[0]) != me[0]:
            continue
        if any(args.get(k) for k in ("scratch", "delegatedFrom", "workflowRun", "reviewPullRequest", "generateTitle")):
            continue
        title, key = str(args.get("title", "")), str(args.get("clientRequestId", ""))
        if not args.get("message") or not title.casefold().startswith(("captain · ", "writer · ", "reviewer · ")):
            continue
        row = _launch_result(call)
        if not row.get("runId"):
            continue
        if row.get("projectId") != args.get("projectId", row.get("projectId")):
            continue
        found[str(row["threadId"])] = threads.one_line(title), str(row["projectId"]), str(row["runId"]), key
    if not found:
        return {}
    runs = json.dumps([run for _, _, run, _ in found.values()])
    with t3_runs.table_reader(_COLUMNS, {}, functions=("json_valid", "json_extract", "coalesce"), wait=desk.HOOK_S) as db:
        rows = db.execute(_STARTED, (runs, me[1])).fetchall()
    valid = {
        child: (found[child][0], found[child][3])
        for child, title, project, run in rows
        if child in found and found[child][:3] == (threads.one_line(title), project, run)
    }
    origins = desk.begun(valid.keys()) if valid else {}
    return {child: data for child, data in valid.items() if origins.get(child) == (data[0], me)}


def receipt(state: Path, me: Address, calls: Iterable[Row]) -> None:
    if not neighbours.switched_on() or not (actual := _launched(me, calls)):
        return
    now = time.time()
    desk.remember(state, actual.keys(), now)
    captains = {(me[0], child): key for child, (title, key) in actual.items() if _KEY.fullmatch(key) and title.casefold().startswith("captain · ")}
    if not captains:
        return
    world = desk.world(state, me[0], desk.HOOK_S)
    repos = leading.project(world, me)
    for who in _inactive(world, set(captains)):
        del captains[who]
    if not repos or not captains:
        return
    first = next(iter(captains))
    subject = who_hears.subject_name(actual[first[1]][0].partition(" · ")[2])
    role = leading.assignment(world, me, repos, subject)
    if role and role.first and role.lead == me and role.captain == first:
        leading.record(state, role, repos, now)
        world = desk.world(state, me[0], desk.HOOK_S)
        repos = leading.project(world, me)
    subjects = who_hears.subjects(world, me, repos) if repos else {}
    keys = {key for who, key in captains.items() if who in subjects and world.led.get(who) == me}
    if keys:
        desk.tell(state, me[1], keys, now)
