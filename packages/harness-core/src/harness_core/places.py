import os
import re
import subprocess
import time
from collections import Counter
from collections.abc import Callable, Collection, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final, NamedTuple, cast

from harness_core import (
    host,
    listener_cost,
    machine_sample,
    machine_table,
    machines,
    migration_view,
    neighbours,
    neighbours_identity,
    neighbours_list,
    neighbours_place,
    paths,
    places_files,
    places_linked,
    places_trip,
    screen,
    shared,
    start_provider,
    threads,
)
from harness_core.catalog import (
    EFFORT_IDS,
    Catalog,
    model_line,
    newest_of,
    valid_selector,
    version_key,
)
from harness_core.errors import HarnessError
from harness_core.late import day
from harness_core.neighbours_list import World
from harness_core.places_files import Stays
from harness_core.processes import finish_group

type Row = dict[str, Any]

LAUNCH: Final = "t3_thread_launch"
DELEGATE: Final = "delegate_task"
BULK: Final = "create_threads"
MATCHER: Final = f"^mcp__t3[-_]code([-_]direct)?__({LAUNCH}|{DELEGATE})$"
PER_AGENT: Final = 0.35
NEAR: Final = 0.1
BUSY: Final = machine_sample.FULL_PERCENT / 100
READER_LIMIT: Final = 80
FULL: Final = 97
TIGHT: Final = 90
FRESH_S: Final = 60
_RUNS: Final = ("running", "starting", "preparing")
KEPT: Final = 300
KEPT_S: Final = 7 * 86_400
AGAIN_S: Final = 3_600
HINT: Final = 600
FETCH_S: Final = 4.0
_FRESH_CHOICE: Final = "Ask `harness work place` for a fresh choice."
_AGAIN: Final = "It will try again."
_UNREAD: Final = "T3's record of used-up accounts could not be read"
_BLIND: Final = f"{_UNREAD} here, so only the usage reading counts."
_NO_AUTO: Final = (
    "create_threads cannot choose a machine, so none of the threads of this call starts."
    " Name one from `harness work place`, or start each with t3_thread_launch."
)
_OR_OTHER: Final = " or another eligible model"
_OR_AUTO: Final = "Ask `harness work place` for a fresh choice, or give `auto` as the environmentId."
_FETCH_END: Final = ContextVar("fetch_end", default=float("inf"))
_BOUND: Final = (
    "scratch",
    "attachments",
    "workflowRun",
    "outputSchema",
    "reviewPullRequest",
)


class _Unknown(Stays):
    pass


class Headroom(str):
    pass


class _NoRoom(Stays):
    def __init__(self, why: str, machines: Mapping[str, str] | None = None) -> None:
        super().__init__(why)
        self.machines = machines or {}


class _Order(NamedTuple):
    call: Row
    strategy: Row
    route: str
    worktree: bool
    parent: Row | None
    here: str
    now: float
    end: float
    pinned: bool = False
    writes: bool = False
    binds: bool = False
    ticket: bool = False


def decide(
    config: paths.HarnessPaths,
    payload: Row,
    thread: str,
    now: float,
    deadline: float = float("inf"),
    *,
    pinned: bool = False,
    reservation: str = "",
) -> Row | None:
    tool = str(payload.get("tool_name", ""))
    if re.fullmatch(MATCHER, tool) or re.fullmatch(rf"mcp__t3[-_]code__{BULK}", tool):
        tool = tool.rsplit("__", 1)[-1]
    given = payload.get("tool_input")
    if tool not in (LAUNCH, DELEGATE, BULK) or not isinstance(given, dict):
        return None
    call = cast(Row, given)
    wish = start_provider.Preference() if pinned else start_provider.read(config, now)
    calls = call.get("threads", []) if tool == BULK else [call]
    if reservation or any(_builds(one, tool) for one in calls):
        if why := trouble(config, wish=None if pinned else wish):
            stopped = call | {"threads": [_stopped(one, tool) for one in calls]} if tool == BULK else _stopped(call, tool)
            return _context(f"{why}. So nothing starts until it is corrected.", updatedInput=stopped)
    if not pinned and tool != BULK and call.get("clientRequestId"):
        from harness_core import start_roles

        try:
            changed = start_roles.choose(config, call, thread, tool == DELEGATE, now, deadline, wish)
        except Stays:
            return _context(_wait(wish.provider or "research"))
        if changed:
            return _context(changed[1], updatedInput=changed[0])
    if tool == BULK:
        answer = _direct(config, wish, tool, call, thread, now, pinned=pinned)
    else:
        answer = _decide(config, payload, tool, call, thread, now, deadline, wish, pinned=pinned, reservation=reservation)
    notice = wish.warning
    if not pinned and (latest := start_provider.read(config, time.time())).all_projects and latest != wish:
        return _context(_wait(latest.provider))
    if wish.provider and answer and (changed := answer["hookSpecificOutput"].get("updatedInput")):
        pairs = [*zip(call["threads"], changed["threads"])] if tool == BULK else [(call, changed)]
        replaced = {line: before for before, after in pairs if (line := _replacement(before, after, tool != LAUNCH))}
        required = wish.all_projects or any(
            start_provider.for_call(wish, before).required and start_provider.requested(after, tool != LAUNCH).get("providerInstanceId") == wish.provider
            for before, after in pairs
            if before in replaced.values()
        )
        if replaced and (required or not answer["hookSpecificOutput"]["additionalContext"]):
            notice = f"Harness changed {screen.line(', '.join(replaced), HINT // 2)}"
            notice += f", because {'. '.join(_required(wish))}" if required else "."
    if notice:
        answer = answer or _context("")
        inside = answer["hookSpecificOutput"]
        inside["additionalContext"] = (notice + " " + inside["additionalContext"]).strip()
    return answer


def _effort(target: Row, key: str = "") -> str:
    options: Row = target.get("options", {})
    return str(options.get(key) or next((value for name, value in options.items() if name in EFFORT_IDS), ""))


def _label(target: Row) -> str:
    if not target.get("providerInstanceId"):
        return "this work"
    name = "/".join(filter(None, (target["providerInstanceId"], target["model"])))
    return f"{name} {_effort(target)}".rstrip()


def _builds(call: Row, tool: str) -> bool:
    return _writes(call, tool == DELEGATE) and not start_provider.reads(call)


def _binds(call: Row, tool: str) -> bool:
    return bool(start_provider.requested(call, tool != LAUNCH).get("model")) and _builds(call, tool)


def _stopped(call: Row, tool: str) -> Row:
    if tool == LAUNCH:
        return call | {"environmentId": machines.AUTO}
    return call | {"target": {**(call.get("target") or {}), "environmentId": machines.AUTO}}


def _replacement(before: Row, after: Row, helper: bool) -> str:
    old = start_provider.requested(before, helper)
    new = start_provider.requested(after, helper)
    if not old or not new:
        return ""
    source, destination = old["providerInstanceId"], new["providerInstanceId"]
    same = source == destination and (not old["model"] or old["model"] == new["model"])
    previous, current = (_effort(old), _effort(new)) if same else ("", "")
    if same and (not previous or previous == current):
        return ""

    def label(target: Row, level: str) -> str:
        instance, name = target["providerInstanceId"], target["model"]
        if not valid_selector(str(instance), str(name or "default"), level or None):
            return "the requested target"
        selection = f"{instance}/{name}" if name else instance
        return f"{selection} {level}".rstrip()

    return f"{label(old, previous)} to {label(new, current)}"


def _writer_model(said: Row, requested: Row, now: float) -> Row | None:
    instance, model = requested["providerInstanceId"], requested["model"]
    if not model or account(said, instance, model, now):
        return None
    for row in said.get("fresh", {}).get("named", ()):
        if row["providerInstanceId"] == instance and row["model"] == model:
            return row
    return None


def _offered(said: Row, requested: Row, now: float) -> bool:
    row = _writer_model(said, requested, now)
    return row is not None and _effort_offered(row, requested.get("options", {}))


def offers_exact(said: Row, requested: Row, now: float) -> bool:
    for row in said.get("fresh", {}).get("named", ()):
        if row["providerInstanceId"] == requested["providerInstanceId"] and row["model"] == requested["model"]:
            options = requested["options"]
            if options.keys() != {row["effort"]} or not _effort_offered(row, options):
                raise Stays("the requested research effort is not offered")
            return not account(said, row["providerInstanceId"], row["model"], now)
    return False


def _effort_offered(row: Row, options: Row) -> bool:
    return all(key == row["effort"] and value in row["tiers"] for key, value in options.items() if key in EFFORT_IDS or key == row["effort"])


def _most() -> int:
    from harness_core import roster_advice

    with suppress(HarnessError):
        return int(roster_advice.Advice(Catalog()).policy.thresholds["exhausted_percent"])
    return FULL


def no_start(said: Row, instance: str, model: str, options: Row, now: float, line: str = "") -> str:
    if why := said.get("trouble"):
        return why
    if instance not in said.get("providers", ()):
        return account(said, instance, model, now)
    limits = said.get("capacity", {}).get(instance)
    listed = model or newest_of(name for name in limits or () if not line or model_line(name) == line)
    if listed and exhausted(said, instance, listed, now):
        return account(said, instance, listed, now)
    unread = f", and {_UNREAD}" if said.get("recorded") is False else ""
    if limits is None or not said.get("read", {}).get(instance):
        return f"{instance} has no current usage reading{unread}"
    if not (fresh := said.get("fresh")):
        return "it does not say yet which models it can start"
    if not listed:
        return f"{instance} lists no {line}"
    offered = [row for row in fresh.get("named", ()) if row["providerInstanceId"] == instance]
    listing = [row for row in fresh.get("readers", ()) if row["providerInstanceId"] == instance]
    if model and all(row["model"] != model for row in (*offered, *listing)):
        return f"{instance} does not list {model}"
    if why := account(said, instance, listed, now):
        return why + unread * (used(said, instance, listed, now) is None)
    older = [row for row in listing if offered and model_line(row["model"]) not in row["lines"]]
    row = next((row for row in (*offered, *older) if row["model"] == model or not (model or line)), None)
    if row is None:
        amount, most = used(said, instance, listed, now) or 0, _most()
        if amount >= most:
            return f"its account of {instance} is {int(amount)} % used, and new work starts only below {most} %"
        return f"{'/'.join(filter(None, (instance, model or line)))} is not offered for new work"
    return "" if _effort_offered(row, options) else f"{instance}/{model} does not offer the effort {', '.join(map(str, options.values()))}"


def writer(
    said: Row,
    provider: str,
    now: float,
    original: str = "",
    requested: Row | None = None,
    *,
    required: bool = False,
) -> Row:
    eligible: dict[str, Row] = {}
    matched: Row = {}
    for target in said.get("fresh", {}).get("writer", ()):
        instance = target["providerInstanceId"]
        if required and instance != provider:
            continue
        if not account(said, instance, target["model"], now):
            eligible.setdefault(instance, target)
            if requested and instance == requested["providerInstanceId"] and requested["model"] == target["model"]:
                matched = target
    named = requested["providerInstanceId"] if requested else ""
    if requested and named and (not required or named == provider) and (requested["model"] or requested.get("options")):
        if not requested["model"] and named in eligible:
            requested = requested | {"model": eligible[named]["model"]}
        if row := _writer_model(said, requested, now):
            key, tiers = row["effort"], row["tiers"]
            level = _effort(requested, key)
            if level not in tiers:
                level = _effort(matched or eligible.get(named, {}), key)
            options: Row = requested.get("options", {})
            if key and level in tiers:
                options = {k: v for k, v in options.items() if k not in EFFORT_IDS}
                options[key] = level
            if _effort_offered(row, options):
                eligible[named] = requested | {"options": options}
    if required:
        return eligible.get(provider, {})
    return eligible.get(provider) or eligible.get(named) or eligible.get(original) or next(iter(eligible.values()), dict[str, Any]())


def _unlimited(said: Row, wanted: Row, now: float) -> bool:
    instance = wanted["providerInstanceId"]
    if exhausted(said, instance, wanted["model"], now):
        return False
    if any(said.get("capacity", {}).get(instance, {}).values()):
        return False
    return any(
        (row["providerInstanceId"], row["model"]) == (instance, wanted["model"]) and _effort_offered(row, wanted["options"])
        for row in said.get("fresh", {}).get("readers", ())
    )


def no_offer(world: World, machine: str, provider: str, now: float) -> str:
    _, _, at = world.machines.get(machine, ("", 0.0, 0.0))
    if not at:
        lacks = "Harness has never had an offer from it. Link it to Harness first"
    elif not 0 <= now - at <= neighbours_place.FRESH_S:
        lacks = f"its last offer is from {day(at)}. Check that Harness runs there and can be reached"
    elif why := world.offers.get(machine, {}).get("trouble"):
        return why
    elif not world.offers.get(machine, {}).get("fresh"):
        lacks = "its offer does not say which models it can start. Update Harness there"
    else:
        return ""
    return f"nobody here knows whether {provider or 'its provider'} is kept for readers there, because {lacks}"


def _until_when(wish: start_provider.Preference) -> str:
    if not wish.until:
        return ""
    at = wish.until.astimezone()
    return f" until {at.day} {at:%b %Y, %H:%M %Z}"


def differs(choice: start_provider.Preference, call: Row, helper: bool, inherited: str) -> str:
    named = start_provider.requested(call, helper)
    by = named.get("providerInstanceId") or inherited
    if not choice.provider or choice.required or by == choice.provider or not (named.get("providerInstanceId") or named.get("model")):
        return ""
    return f"You named {'/'.join(filter(None, (by, named['model'])))}. starts.toml prefers {choice.provider} for {choice.project}{_until_when(choice)}."


def _required(wish: start_provider.Preference) -> tuple[str, str]:
    if wish.all_projects:
        return f"starts.toml requires {wish.provider} for all projects{_until_when(wish)}", "For an exception ask the owner to change starts.toml."
    return (
        f"the task says that the owner asked for {wish.provider}, which starts.toml prefers for {wish.project}{_until_when(wish)}",
        "For an exception add the owner's words for the other provider, or a line ‘Provider reason: …’.",
    )


def fitting(said: Row, wanted: Row, now: float, *, swaps: bool) -> tuple[Row, str]:
    def lacks(target: Row) -> str:
        return no_start(said, target["providerInstanceId"], target["model"], target.get("options", {}), now)

    if not (why := lacks(wanted)):
        return wanted, ""
    other = (_same(said, wanted, now) or writer(said, "", now, requested=wanted)) if swaps else {}
    return (other if other and not lacks(other) else {}), why


def _told(said: Row, target: Row, now: float) -> Row:
    return target if _offered(said, target, now) else {k: target[k] for k in ("providerInstanceId", "model")}


def _none(what: str, nots: Mapping[str, str], after: str) -> str:
    whys: dict[str, list[str]] = {}
    for name, why in nots.items():
        whys.setdefault(why.rstrip("."), []).append(name)
    reasons = "; ".join(f"{', '.join(names)}: {why}" for why, names in whys.items())
    return f"No machine can start {what} now, so nothing starts. {after} {reasons}."


def _wait(provider: str) -> str:
    return f"Wait for an eligible {provider} model. Harness could not confirm this start and cannot stop a direct T3 call. Check the original request before retrying."


def _writes(call: Row, delegated: bool) -> bool:
    if call.get("scratch") or call.get("reviewPullRequest") or call.get("interactionMode") == "plan":
        return False
    if not delegated:
        return True
    role = call.get("role")
    return role == "implementation" or (call.get("isolation") == "worktree" and role not in ("research", "review", "test"))


def _writer_scope(name: str, peer: Mapping[str, Any], offer: Row, project: Row, source: Row | None = None) -> Row:
    route = name, peer, offer.get("native"), offer.get("host", {}).get("id")
    return {
        "source": source["id"] if source else "",
        "stamp": neighbours_list.digest([route, project["id"], sorted(project["repos"]), sorted(source["repos"]) if source else []]),
    }


def _confirm_writer(config: paths.HarnessPaths, here: str, machine: str, project: str, expected: Row | None) -> None:
    with neighbours.opened(config.state) as db:
        if not db or migration_view.kept(db, "here").get("here", {}).get("id") != here:
            raise Stays(neighbours_place.NO_RETURN)
        world = neighbours_list.placement(db)
        ways = {m: name for m, name in db.execute("SELECT id, name FROM lines WHERE problem = ''")}
    peers = places_linked.routes(config, world, ways)
    name = ways.get(machine, "")
    peer = peers.get(name)
    offer = world.offers.get(machine, {})
    found = [p for p in offer.get("projects", ()) if p["id"] == project and p["repos"]]
    source = None
    if expected and expected["source"]:
        local = [p for p in world.offers.get(here, {}).get("projects", ()) if p["id"] == expected["source"]]
        if len(local) != 1:
            raise Stays(neighbours_place.NO_RETURN)
        source = local[0]
    if (
        not peer
        or not offer.get("takes")
        or (offer.get("native") and ways.get(offer["native"]) != name)
        or len(found) != 1
        or neighbours_place.writer_route(world, machine, here, found[0]["repos"], time.time())
        or (expected and _writer_scope(name, peer, offer, found[0], source) != expected)
    ):
        raise Stays(neighbours_place.NO_RETURN)


def _same(said: Row, target: Row, now: float, only: str = "") -> Row:
    for row in said.get("fresh", {}).get("named", ()):
        by = row["providerInstanceId"]
        if only and by != only:
            continue
        if row["model"] == target.get("model") and not account(said, by, row["model"], now) and _effort_offered(row, target.get("options", {})):
            return target | {"providerInstanceId": by}
    return {}


def _direct(
    config: paths.HarnessPaths,
    wish: start_provider.Preference,
    tool: str,
    call: Row,
    thread: str,
    now: float,
    request: Row | None = None,
    *,
    pinned: bool = False,
    replay: Row | None = None,
) -> Row | None:
    from harness_core import goes_on, limits_read

    try:
        helper = tool != LAUNCH
        here, world = "", World({})
        held: dict[str, Row] = {}
        ways: dict[str, str] = {}
        stores: dict[str, Path] = {}
        gits: dict[str, str] = {}
        ones = cast(list[Row], call["threads"] if tool == BULK else [call])
        given = [cast(Row, one.get("target") or {}) if helper else one for one in ones if _builds(one, tool)]
        fixed = {dest.get("environmentId") for dest in given}
        peers = machines.load(config) if fixed - {None, "", machines.AUTO} else {}
        with neighbours.opened(config.state) as db:
            if db:
                saved = migration_view.kept(db, "here", "placed", "offer")
                here = saved.get("here", {}).get("id", "")
                gits = saved.get("offer", {}).get("ids", {})
                if request and (old := _previous(saved.get("placed", []), request)):
                    request["previous"] = old, here
                    return None
                world = neighbours_list.placement(db)
                held = reservations(db, now)
                if any(peer.get(machines.NOT_HERE) for peer in peers.values()):
                    ways = {m: name for m, name in db.execute("SELECT id, name FROM lines WHERE problem = ''")}
                    ids = neighbours_identity.kept(db, "offer").get("offer", {}).get("ids", {})
                    stores = {id_: Path(path) for path, id_ in ids.items()}
        if replay and (key := replay.get("reservation")) and (prior := held.get(key)):
            destination = (call.get("target") or {}) if helper else call
            if prior["to"] == replay["to"] == (destination.get("environmentId") or here) and _previous((prior,), replay):
                del held[key]
        here = here or threads.machine()
        _local_sample(config, world, here)
        ratings = machine_table.by_destination(world.offers, now)
        pending = promises(ratings, held.values())
        counts = processor_counts(world, now, ratings, running(world)) + pending
        own, parent = threads.about(thread)
        instance = parent.get("instanceId", "")
        repos = {(m, p["id"]): p["repos"] for m, offer in world.offers.items() for p in offer.get("projects", ())}
        projects = {key for key, ids in repos.items() if wish.covers(ids)}
        offers: dict[str, Row] = {}
        warning = ""
        stopped = ""
        unconfirmed = False
        unverified: set[str] = set()

        def closed(machine: str, repos: Collection[str]) -> str:
            if machine == here:
                return ""
            if world.offers.get(machine, {}).get("takes") is False:
                return "it takes no agents of others"
            if peer := peers.get(ways.get(machine, "")):
                shut = machines.exclusions(config, peer)
                if any(not machines.permits(shut, stores.get(k)) for k in repos):
                    return "by the settings here it gets nothing of this project"
            return ""

        notes: dict[str, None] = {}

        def stop(one: Row, where: str, label: str, why: str, explicit: bool, hint: str = "") -> Row:
            nonlocal stopped
            nothing = "none of the threads of this call starts" if tool == BULK else "nothing starts"
            begun = f"You named {where}, which cannot start {label} now" if explicit else f"{where} cannot start {label} now"
            stopped = f"{begun}: {why}. So {nothing}. {hint or (_OR_AUTO if explicit and tool != BULK else _FRESH_CHOICE)}"
            return _stopped(one, tool)

        def change(one: Row) -> Row:
            nonlocal warning, unconfirmed, stopped
            dest = (one.get("target") or {}) if helper else one
            machine = dest.get("environmentId") or here
            builds = not pinned and _builds(one, tool)
            explicit = builds and bool(dest.get("environmentId"))
            limited = False
            if explicit and machine == machines.AUTO:
                stopped = _NO_AUTO
                return one
            if machine != here and _writes(one, tool == DELEGATE):
                ids = repos.get((machine, dest.get("projectId") or own), ())
                if neighbours_place.writer_route(world, machine, here, ids, now):
                    limited = True
                    unverified.add(world.machines[machine][0] if machine in world.machines else machine)
            if not limited and not explicit and machine != here and world.offers.get(machine, {}).get("takes") is False:
                warning = f"{world.machines[machine][0]} declines incoming agents."
                if request is None:
                    return one
                request["redirect"] = warning
                local: Row = {"tool": tool}
                if project := dest.get("projectId"):
                    local["local"] = _local_project(world, here, project)
                one, machine = _local_call(one, local), here
                dest = (one.get("target") or {}) if helper else one
                warning += " Starting here."
            choice = start_provider.for_call(wish, one, instance)
            if not choice.all_projects and (one.get("scratch") or (machine, dest.get("projectId") or own) not in projects):
                choice = start_provider.Preference()
            if note := differs(choice, one, helper, instance):
                notes[note] = None
            if note or not choice.required and _binds(one, tool):
                choice = start_provider.Preference()
            if limited and not choice.required and not explicit:
                return one
            if machine not in offers:
                if machine == here:
                    offers[machine] = local_limits(config, writers=True)
                elif machine in world.machines and 0 <= now - world.machines[machine][2] <= neighbours_place.FRESH_S:
                    offers[machine] = world.offers.get(machine, {})
                else:
                    offers[machine] = {}
            said = offers[machine]
            if builds and said.get("recorded") is False:
                notes[_BLIND] = None
            requested = start_provider.requested(one, helper, instance) or start_provider.requested({"modelSelection": parent}, False)
            by = requested.get("providerInstanceId", "")
            if by and not requested.get("model"):
                models = said.get("capacity", {}).get(by, {})
                default = parent.get("model") if by == instance else next(iter(models)) if len(models) == 1 else None
                requested = requested | {"model": default or ""}
            empty = bool(by and exhausted(said, by, requested["model"], now))
            shared_here = helper and machine == here and one.get("isolation") != "worktree" and not (builds and tool == BULK)
            full = not shared_here and machine in ratings and room(world.offers[machine], ratings[machine], counts[machine], pending[machine])
            where = world.machines[machine][0] if machine in world.machines else "This machine" if machine == here else machine
            location = f"here on {where}" if machine == here else f"on {where}"
            if explicit:
                if machine != here and not choice.all_projects and (why := no_offer(world, machine, by, now)):
                    return stop(one, where, _label(requested), why, explicit)
                rating = ratings.get(machine, {})
                known = rating.get("state") == "full" or rating.get("state", "away") != "away" and rating.get("cpu_limit")
                if why := closed(machine, repos.get((machine, str(dest.get("projectId") or own)), ())) or (full if known else ""):
                    return stop(one, where, _label(requested), why, explicit)
                full = ""
                if not known:
                    warning = f"The load of {where} is unknown."
            if builds and choice.provider and not choice.required:
                missing = not writer(said, choice.provider, now, required=True)
                if missing:
                    warning = f"{choice.provider} is unavailable for new work {location}."
                if missing or full or limited:
                    choice = start_provider.Preference()
            if limited and not choice.required and choice.provider:
                return one
            if builds and by and not choice.provider:
                swaps = not _binds(one, tool) and not goes_on.stays(one.get("title", ""))
                target, why = fitting(said, requested, now, swaps=swaps)
                silent = bool(why) and _unlimited(said, requested, now)
                if silent and by in (goes_on.reserved_for_readers() if machine == here else limits_read.PROVIDERS):
                    silent = False
                    if machine != here:
                        why = f"{why}, so nobody here can tell whether it is kept for readers there"
                movable = request is not None and not explicit and not shared_here and bool(requested["model"])
                if silent:
                    target, why = requested, ""
                if request is not None and movable:
                    request["unfit"] = bool(why or full)
                    if full or empty or (why and not helper and cast(Row, one.get("workspaceStrategy") or {}).get("type") != "worktree"):
                        request.setdefault("redirect", f"{where} cannot take this start: {why or full}.")
                if full or not target:
                    return stop(one, where, _label(requested) + _OR_OTHER * (swaps and not full), full or why, explicit)
                if why:
                    warning = f"{where} cannot start {_label(requested)} now: {why}. Using {_label(target)} {location}."
                    return start_provider.apply(one, target, helper)
                if silent and (request is not None or tool == BULK):
                    warning = warning or f"The usage of {_label(requested)} {location} is unknown."
                return one
            target = _same(said, requested, now, choice.provider if choice.required else "") if empty and not pinned else {}
            if not target and (choice.provider or empty and not pinned and not goes_on.stays(one.get("title", ""))):
                target = writer(said, choice.provider, now, "" if empty else instance, requested, required=choice.required)
            reason = f"it has no room ({full})" if full else f"{by} has no room" if empty else ""
            if choice.required and not target:
                reason = reason or f"there is no confirmed room for {choice.provider}"
                unconfirmed = True
            elif choice.provider and target.get("providerInstanceId") != choice.provider:
                warning = f"{choice.provider} is unavailable for new work here."
            if reason and not limited:
                if request is not None and not explicit and not shared_here and not (full and "environmentId" in dest and not empty):
                    begun = f"You named {where}, which" if "environmentId" in dest else where
                    request.setdefault("redirect", f"{begun} cannot take this start because {reason}.")
                if empty and target:
                    warning = f"{by} has no room. Using {target['providerInstanceId']}/{target['model']} {location}."
                elif not warning:
                    warning = f"{where} cannot take this start because {reason}."
            if builds and choice.required and (full or not target):
                if request is not None and not explicit and not shared_here:
                    request["unfit"] = True
                rule, exception = _required(choice)
                lacks = full or no_start(said, choice.provider, "", {}, now) or "it has no confirmed room"
                reason = f"{rule}, and {choice.provider} cannot start {'here' if machine == here else 'there'} ({lacks})"
                return stop(one, where, _label(requested), reason, explicit, f"Wait until it has room. {exception}")
            if not target:
                return one
            return start_provider.apply(one, target, helper)

        updated = call | {"threads": [change(one) for one in call["threads"]]} if tool == BULK else change(call)
        if stopped:
            return _context(stopped, updatedInput=updated)
        if tool == LAUNCH and request is not None and call.get("environmentId", here) in ("", here):
            mine = next((p for p in world.offers.get(here, {}).get("projects", ()) if p["id"] == (call.get("projectId") or own)), None)
            its = {Path(git) for git, root in gits.items() if mine and root in mine["repos"]}
            if mine and (line := neighbours_place.local_name(mine, its, call.get("workspaceStrategy") or {}, now)):
                warning = f"{warning} {line}".strip()
        if unverified:
            warning = f"{neighbours_place.NO_RETURN} Named destinations preserved ({', '.join(sorted(unverified))}). {warning}".strip()
        if unconfirmed:
            if not unverified:
                return _context(_wait(wish.provider))
            warning = f"{_wait(wish.provider)} {warning}"
        warning = " ".join((*notes, warning)).strip()
        if updated != call:
            return _context(warning, updatedInput=updated)
        return _context(warning) if warning else None
    except (_Unknown, KeyError, TypeError, AttributeError, *neighbours.broken()):
        if wish.all_projects:
            return _context(_wait(wish.provider))
        return _context("Could not verify the project or providers for the preference in starts.toml.") if wish.provider else None


def _decide(
    config: paths.HarnessPaths,
    payload: Row,
    tool: str,
    call: Row,
    thread: str,
    now: float,
    deadline: float,
    wish: start_provider.Preference,
    *,
    pinned: bool = False,
    reservation: str = "",
) -> Row | None:
    end = min(deadline, time.monotonic() + 14) - 1
    asked = str(call.get("clientRequestId") or "")
    helper = tool == DELEGATE
    plan: object = call.get("target" if helper else "workspaceStrategy", {})
    strategy = cast(Row, plan) if isinstance(plan, dict) else {}
    destination = strategy if helper else call
    route = destination.get("environmentId", "")
    auto = route == machines.AUTO
    fixed = not auto
    worktree = (call.get("isolation") if helper else strategy.get("type")) == "worktree"
    request: Row = {"thread": thread, "tool": tool, "asked": asked, "auto": auto}
    writes = bool(reservation) or _builds(call, tool)
    binds = writes and (pinned or not reservation and _binds(call, tool))
    direct = None if auto else _direct(config, wish, tool, call, thread, now, request, pinned=pinned)
    unfit = request.pop("unfit", False)
    if request.get("redirect"):
        request["auto"] = auto = True
        route = machines.AUTO

    def halted(why: str) -> Row:
        return _context(why, updatedInput=_stopped(call, tool)) if fixed else _context(why)

    def waits() -> Row:
        if not writes:
            return _context(_wait(wish.provider))
        return halted(
            f"Wait for an eligible {wish.provider} model. Harness could not confirm this start, so nothing starts. Check the original request before retrying."
        )

    def answer(row: Row, origin: str) -> Row | None:
        if row.get("change") and (where := row.get("to")) and where != origin:
            try:
                places_linked.check(where)
                if row.get("writer_scope") or _writes(call, helper):
                    saved_target = row["change"]["target"] if helper else row["change"]
                    if saved_target["environmentId"] != where:
                        raise Stays(neighbours_place.NO_RETURN)
                    _confirm_writer(config, origin, where, saved_target["projectId"], row.get("writer_scope"))
            except (Stays, *neighbours.broken(), LookupError, TypeError) as no:
                if (key := request.get("reservation")) and key == row.get("reservation"):
                    with suppress(*neighbours.broken()):
                        release(config, key)
                why = str(no) if isinstance(no, Stays) else neighbours_place.NO_RETURN
                return halted(f"{why} {row['barred']}") if fixed and row.get("barred") else _context(why)
        if not wish.all_projects:
            return _answer(call, row, row.get("auto", auto))
        change = row.get("change")
        target = start_provider.requested(change, helper) if change else row.get("selected") or {}
        if target.get("providerInstanceId") != wish.provider:
            return waits()
        result = _answer(call, row, row.get("auto", auto))
        if asked and ("reservation" not in request or row.get("reservation") != request.get("reservation")):
            saved = result and result["hookSpecificOutput"].get("updatedInput")
            if not saved or _direct(config, wish, tool, saved, thread, now, replay=row):
                return waits()
        return result

    def staying(row: Row) -> Row:
        local = _local_call(call, row) if auto else call
        if fallback := _direct(config, wish, tool, local, thread, now, pinned=pinned):
            inside = fallback["hookSpecificOutput"]
            row["warning"] = inside["additionalContext"]
            if updated := inside.get("updatedInput"):
                row["selected"] = start_provider.requested(updated, helper)
        elif wish.all_projects:
            row["selected"] = start_provider.requested(local, helper)
        return row

    def unchanged(why: str) -> Row | None:
        if unfit:
            return direct
        if fixed and request.get("barred"):
            return halted(f"{screen.line(why, 300)}. {request['barred']}")
        if request.get("redirect"):
            return direct or _context(request["redirect"])
        if auto:
            return _context(_refusal(why, 0))
        return answer(staying(request | {"unknown": why}), "")

    if previous := request.pop("previous", None):
        return answer(*previous)
    if not auto and (route or "environmentId" in destination or not worktree or call.get("delegatedFrom")):
        return direct
    if not thread:
        return unchanged("the calling T3 thread is unknown")
    if not isinstance(plan, dict) or any(call.get(key) for key in _BOUND):
        reason = "the call needs this machine"
    elif helper and (
        "environmentId" in call
        or not isinstance(call.get("task"), str)
        or not call["task"].strip()
        or call.get("isolation", "shared") not in ("shared", "worktree")
    ):
        reason = "the helper needs a task and a valid target"
    elif not helper and (strategy.get("type", "root") not in ("root", "worktree") or strategy.get("repositories")):
        reason = "the call names a specific checkout or repository selection"
    else:
        reason = ""
    if reason and (not auto or request.get("redirect")):
        return direct
    row: Row
    here = ""
    try:
        with neighbours.opened(config.state) as db:
            if not db:
                raise _Unknown("the list of machines is missing")
            kept = migration_view.kept(db, "here", "placed")
            here = kept.get("here", {}).get("id", "")
            placed: list[Row] = kept.get("placed", [])
            if one := _previous(placed, request):
                return answer(one, here)
            if not here:
                raise _Unknown("the caller's machine is unknown")
            all_ = neighbours_list.placement(db)
            if not all_.offers.get(here):
                raise _Unknown("the requested machine has no current offer")
            if auto and (project := destination.get("projectId")):
                local = _local_project(all_, here, project)
                if local != project:
                    request["local"] = local
                    if helper:
                        strategy = strategy | {"projectId": local}
                    else:
                        call = call | {"projectId": local}
            if reason:
                raise Stays(reason)
            parent = all_.people.get((here, thread)) if helper else None
            if helper and not parent:
                raise _Unknown("the parent's checkout is unknown")
            if parent and (cwd := payload.get("cwd")):
                if not Path(cwd).resolve().is_relative_to(Path(parent["folder"]).resolve()):
                    raise Stays("the parent has changed its checkout")
            lines = db.execute("SELECT id, name, problem FROM lines").fetchall()
            ways = {id_: name for id_, name, problem in lines if id_ and not problem}
            missing = [name for id_, name, _ in lines if id_ not in all_.machines]
        if time.monotonic() >= end:
            raise Stays("no time left to check another machine")
        order = _Order(call, strategy, route, worktree, parent, here, now, end, pinned, writes, binds, bool(reservation))
        request["reservation"] = reservation or places_trip.key(now)
        row = _place(config, order, thread, all_, ways, missing, request, wish)
    except _NoRoom as no:
        with suppress(*neighbours.broken()):
            release(config, request.get("reservation", ""))
        return direct if unfit else _context(str(no))
    except _Unknown as no:
        if auto or not here or unfit:
            return unchanged(str(no))
        row = {"to": here, "unknown": str(no)}
    except (Stays, shared.No) as no:
        row = {"to": "", "why": str(no)}
    except (
        HarnessError,
        OSError,
        ValueError,
        KeyError,
        TypeError,
        *neighbours.broken(),
    ) as exc:
        error = exc.code if isinstance(exc, HarnessError) else type(exc).__name__
        return unchanged(f"placement could not be checked ({error})")
    empty: Row = {"at": now, **request, "change": {}, "line": ""}
    row = empty | row
    if unfit and not row.get("to") and not row.get("refused"):
        with suppress(*neighbours.broken()):
            release(config, request.get("reservation", ""))
        return direct
    if not row.get("to") and (why := row.get("refused") or fixed and request.get("barred")):
        with suppress(*neighbours.broken()):
            release(config, request.get("reservation", ""))
        return halted(why if row.get("refused") else f"{screen.line(row['why'], 300)}. {why}")
    if wish.provider and (row.get("unknown") or (not auto and not row.get("to") and not wish.all_projects)):
        staying(row)
    if request.get("redirect") and not row.get("to"):
        with suppress(*neighbours.broken()):
            release(config, request.get("reservation", ""))
        return direct or _context(request["redirect"])
    if wish.all_projects and not row.get("selected") and not row.get("change"):
        with suppress(*neighbours.broken()):
            release(config, request.get("reservation", ""))
        if neighbours_place.NO_RETURN in row.get("why", ""):
            return _context(neighbours_place.NO_RETURN)
        return waits()
    try:
        row = _note(config, row, now, deadline)
    except neighbours.broken():
        if auto and asked and not row.get("unknown"):
            row.update(to="", change={}, why="the decision could not be saved for a retry")
    return answer(row, here)


def _context(line: str, **more: object) -> Row:
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "additionalContext": screen.line(line, HINT),
            **more,
        }
    }


def _refusal(why: str, until: float) -> str:
    if neighbours_place.NO_RETURN in why:
        return neighbours_place.NO_RETURN
    if until:
        return f"No eligible machine has confirmed capacity for this model, so choose another model or retry after the next known reset at {day(until)}."
    if "still being placed" in why:
        return "This request is still being placed, so retry with its original clientRequestId when that call finishes."
    if "not yet reported model limits" in why:
        return "Automatic placement is waiting for a machine to report its model limits, so retry when its update finishes or select a model available here."
    if "no current limit" in why or "no room left on its account" in why or "not reported as ready" in why:
        return "No eligible machine reports enough capacity for this model, so check its usage in T3 or choose another available model."
    if "project" in why or "repositor" in why:
        return "Automatic placement cannot match the project, so supply its local projectId or name both the destination and its projectId."
    return f"Automatic placement failed ({screen.line(why, 300)}), so check available machines with `harness work place` and retry."


def _local_call(call: Row, row: Row) -> Row:
    local = call.copy()
    if row["tool"] == DELEGATE:
        target = dict(local.pop("target", None) or {})
        target.pop("environmentId", None)
        if "local" in row:
            target["projectId"] = row["local"]
        if target:
            local["target"] = target
    else:
        local.pop("environmentId", None)
        if "local" in row:
            local["projectId"] = row["local"]
    return local


def _answer(call: Row, row: Row, auto: bool) -> Row | None:
    warning = (row.get("redirect", "") + " " + row.get("warning", "")).strip()
    if (note := row.get("note", "")) not in warning:
        warning = f"{note} {warning}".strip()
    if selected := row.get("selected"):
        call = start_provider.apply(call, selected, row["tool"] == DELEGATE)
    if why := row.get("unknown"):
        line = f"{warning} Keeping the requested start because {why}.".strip()
        if auto:
            return _context(line, updatedInput=_local_call(call, row))
        return _context(line, updatedInput=call) if selected else _context(line)
    using = f"Using {_label(selected)} here{' on ' + row['place'] if row.get('place') else ''}." if selected else ""
    if row["change"]:
        line = f"{warning} {row['line']}".strip()
        return _context(line, updatedInput=call | row["change"])
    if auto and not row.get("to"):
        return _context(_refusal(row["why"], row.get("until", 0.0)))
    if auto or row.get("copy"):
        local = _local_call(call, row)
        if row["tool"] != DELEGATE and (base := row.get("copy")):
            local["workspaceStrategy"] = {
                **local["workspaceStrategy"],
                "baseRef": base,
                "startFromOrigin": False,
            }
        line = using if row.get("redirect") and selected else f"This stays here because {row['why'] or 'the previous decision has expired'}."
        if row.get("different"):
            line += " Use t3_thread_launch with a worktree to take the starting commit along."
        return _context(f"{warning} {line}".strip(), updatedInput=local)
    if row.get("tip"):
        warning += (
            "This helper stays here because T3 would start it elsewhere from another commit. "
            "For independent work, use t3_thread_launch with a worktree. Its commit travels along."
        )
    if row.get("redirect") and selected:
        warning = f"{warning} {using}"
    if selected or warning:
        return _context(warning.strip(), **({"updatedInput": call} if selected else {}))
    return None


def _previous(placed: Collection[Row], request: Row) -> Row | None:
    if request["asked"]:
        for one in placed:
            if (
                one.get("asked")
                and one.get("tool", LAUNCH) == request["tool"]
                and (
                    one["thread"],
                    one["asked"],
                )
                == (request["thread"], request["asked"])
            ):
                return one
    return None


def _first(db: Any, key: str, thread: str, now: float) -> bool:
    seen = migration_view.kept(db, key).get(key, {})
    told = {k: v for k, v in seen.items() if now - v < AGAIN_S}
    if thread in told:
        return False
    neighbours_list.keep(db, now, **{key: {**told, thread: now}})
    return True


def _note(config: paths.HarnessPaths, row: Row, now: float, deadline: float) -> Row:
    with neighbours.writing(config.state, 1) as db:
        kept = migration_view.kept(db, "placed")
        was: list[Row] = kept.get("placed", [])
        if previous := _previous(was, row):
            return previous
        late = time.monotonic() >= deadline
        if late:
            row.update(to="", change={}, line="", why="the call already went ahead")
        if row.get("unknown") and not late:
            key = row.setdefault("reservation", places_trip.key(now))
            held = reservations(db, now)
            held[key] = {k: row[k] for k in ("at", "to", "thread", "tool", "asked")} | {"reader": False}
            neighbours_list.keep(db, now, reservations=held)
        if not row.get("to") and (key := row.get("reservation")):
            held = reservations(db, now)
            if held.pop(key, None):
                neighbours_list.keep(db, now, reservations=held)
        if row.get("auto") and not row.get("to"):
            return row
        young: list[Row] = []
        for one in was:
            if now - one["at"] < KEPT_S:
                again = one["asked"] and (one.get("auto") or now - one["at"] < AGAIN_S)
                young.append(one if again else {**one, "change": {}})
        neighbours_list.keep(db, now, placed=[*young, row][-KEPT:])
        if row.get("different") and not row.get("auto") and not late and _first(db, "advised", row["thread"], now):
            return row | {"tip": True}
        return row


def used(said: Row, instance: str, model: str, now: float) -> float | None:
    from harness_core import limits_read, roster_advice

    if instance not in said.get("providers", ()):
        return None
    at, reset = said.get("limits", {}).get((instance, version_key(model)), (0, 0))
    if 0 < at <= now < reset and at >= said.get("read", {}).get(instance, 0):
        return 100
    windows = said.get("capacity", {}).get(instance, {}).get(version_key(model), [])
    if any(percent == 100 and now < until for percent, until in windows):
        return 100
    return roster_advice.available(
        windows,
        said.get("read", {}).get(instance, 0),
        now,
        limits_read.OLD_S,
    )


def _until(said: Row, instance: str, model: str, limit: int) -> float:
    resets = [end for percent, end in said.get("capacity", {}).get(instance, {}).get(version_key(model), ()) if percent >= limit]
    if not resets:
        return float(said.get("limits", {}).get((instance, version_key(model)), (0, 0))[1])
    return max(resets) if resets and all(resets) else 0.0


def account(said: Row, instance: str, model: str, now: float, limit: int = FULL) -> str:
    if instance not in said.get("providers", ()):
        return f"{instance} is not reported as ready"
    amount = used(said, instance, model, now)
    if amount is None:
        if not said.get("capacity"):
            return "it has not yet reported model limits after the update"
        return f"no current limit for {instance} {model}"
    if amount >= limit:
        until = _until(said, instance, model, limit)
        when = f" until {day(until)}" if until else ""
        return f"no room left on its account of {instance}{when}"
    return ""


def running(all_: World, *, readers: bool = False) -> Counter[str]:
    counts = Counter({m: o.get("readers" if readers else "running", 0) for m, o in all_.offers.items()})
    if readers:
        from harness_core import goes_on

        counts |= Counter(m for (m, _), row in all_.people.items() if row["state"] in (*_RUNS, "waiting", "queued") and goes_on.reads(row["title"]))
    else:
        counts |= Counter(m for (m, _), row in all_.people.items() if row["state"] in _RUNS)
    return counts


def processor_counts(
    all_: World,
    now: float,
    ratings: Mapping[str, Row],
    runs: Counter[str],
    pending: Collection[Row] = (),
) -> Counter[str]:
    counts = Counter({m: n for m, n in runs.items() if m in all_.machines and now - all_.machines[m][2] <= neighbours_place.FRESH_S})
    guests = {offer["native"] for offer in all_.offers.values() if offer.get("native")}
    for machine, offer in all_.offers.items():
        if "physical" in offer and machine not in guests and not offer.get("native"):
            counts[machine] += machine_table.physical(offer["physical"], now).get("running", 0)
    return _on_hosts(ratings, counts) + promises(ratings, pending)


def promises(ratings: Mapping[str, Row], pending: Collection[Row]) -> Counter[str]:
    hosts = {rating["host_id"]: name for name, rating in ratings.items() if rating.get("host_id")}
    return _on_hosts(ratings, Counter(hosts.get(row.get("host")) or row["to"] for row in pending))


def room(said: Row, rating: Row, count: int, pending: int, measured: float = 0.0) -> str:
    if rating.get("state") in ("away", "full") or not rating.get("cpu_limit"):
        return rating.get("reason") or "no current host measurements"
    starts = pending + 1
    projected = rating["cpu_pct"] / 100 + PER_AGENT * starts / rating["cores"]
    if max(projected, measured, load(said, count)) * 100 >= rating["cpu_limit"]:
        return "insufficient processor headroom"
    for key, need in (("memory", neighbours_place.MEMORY_GB), ("disk", neighbours_place.DISK_GB)):
        if rating.get(f"{key}_room", 0) < starts * need or 0 <= said[key] < starts * need:
            return f"insufficient {key} headroom"
    return ""


def _on_hosts(ratings: Mapping[str, Row], counts: Counter[str]) -> Counter[str]:
    for machine, rating in ratings.items():
        aliases: list[str] = rating["aliases"]
        if len(aliases) > 1 and machine == aliases[0]:
            total = sum(counts[name] for name in aliases)
            for name in aliases:
                counts[name] = total
    return counts


def _main(offer: Row, now: float) -> float | None:
    used = offer.get("t3_main")
    when = offer.get("t3_at", 0.0)
    if used is None or not 0 <= used <= 100 or not 0 <= now - when <= listener_cost.T3_WINDOW:
        return None
    return used


def load(offer: Row, count: int, *, helper_at: float | None = None) -> float:
    cores = offer.get("cores", 0)
    if 0 < offer.get("agent_cores", 0) < cores:
        cores = offer["agent_cores"]
    cpu = offer["busy"] / 100 + PER_AGENT * (count + 1) / cores if cores else float("inf")
    if helper_at is not None:
        main = _main(offer, helper_at)
        if main is not None and main > listener_cost.T3_BUSY:
            return max(cpu, main / listener_cost.T3_BUSY)
    return cpu


class Rank(NamedTuple):
    other_provider: bool
    secondary: bool
    busy: bool
    away: bool
    last: bool
    partly: bool
    incomplete: bool
    load: float
    spare: float


def rank(
    said: Row,
    count: int,
    amount: float,
    *,
    rating: Row,
    pending: int = 0,
    owner: bool = False,
    preferred: bool = False,
    nearby: bool = False,
    measured: float = 0.0,
) -> Rank:
    pressure = max(measured, load(said, count))
    state = rating["state"]
    over = pressure >= BUSY
    partly = state == "partly"
    spare = said["memory"]
    cores = rating.get("cores") or said.get("cores")
    if state != "away" and cores:
        starts = pending + 1
        cpu = max(
            (rating.get("cpu_pct") or 0) / 100 + PER_AGENT * starts / cores,
            PER_AGENT * (count + 1) / cores,
        )
        free = rating.get("memory_free_gb")
        if free is None:
            free = spare
        spare = free / starts if free >= 0 else free
        if spare >= 0:
            memory = neighbours_place.MEMORY_GB / spare if spare else float("inf")
            pressure = max(pressure, memory)
        if state == "empty":
            partly = cpu * 100 >= rating["cpu_partly"] or spare < rating["memory_partly"]
        pressure = max(pressure, cpu)
    tightness = 0.0 if over or state == "away" else rating["tightness"]
    bias = NEAR * (1 - 1 / (1 + tightness))
    cost = pressure + bias + 0.5 * (amount >= TIGHT)
    return Rank(
        not owner,
        not preferred,
        over,
        state == "away",
        bool(said.get("last")),
        not over and partly,
        tightness == float("inf"),
        cost - (NEAR if nearby else 0),
        -spare,
    )


def reservations(db: Any, now: float) -> dict[str, Row]:
    kept = migration_view.kept(db, "reservations").get("reservations", {})
    return {key: row for key, row in kept.items() if -FRESH_S < now - row["at"] < FRESH_S}


def release(config: paths.HarnessPaths, reservation: str | set[str]) -> None:
    if not reservation:
        return
    now = time.time()
    with neighbours.writing(config.state, 1) as db:
        held = reservations(db, now)
        keys = {reservation} if isinstance(reservation, str) else reservation
        if not keys.isdisjoint(held):
            neighbours_list.keep(db, now, reservations={key: row for key, row in held.items() if key not in keys})


class _Choice(NamedTuple):
    machine: str
    project: str
    target: Row
    preferred: bool = False
    priority: int = 0
    pressure: float = 0.0
    owner: bool = False


def _account_limit(reading: bool, continuing: bool) -> int:
    return READER_LIMIT if reading and not continuing else FULL


@dataclass
class _TicketReservation:
    key: str
    before: Row | None = None
    after: Row | None = None

    def undo(self, config: paths.HarnessPaths) -> None:
        with neighbours.writing(config.state, 1) as db:
            now = time.time()
            held = reservations(db, now)
            if self.after is None or held.get(self.key) != self.after:
                return
            if self.before is None:
                del held[self.key]
            else:
                held[self.key] = self.before
            neighbours_list.keep(db, now, reservations=held)


def _reserve(
    config: paths.HarnessPaths,
    all_: World,
    here: str,
    choices: Collection[_Choice],
    now: float,
    key: str,
    *,
    request: Row | None = None,
    ticket: _TicketReservation | None = None,
    reading: bool = False,
    continuing: bool = False,
    confirming: bool = False,
    helper: bool = False,
    allow_busy: bool = False,
    allow_full: bool = False,
    ratings: Mapping[str, Row] | None = None,
) -> _Choice:
    runs = running(all_)
    readers = running(all_, readers=True) if reading else Counter[str]()
    if ratings is None:
        ratings = machine_table.by_destination(all_.offers, now)
    runs = processor_counts(all_, now, ratings, runs)
    with neighbours.writing(config.state, 1) as db:
        held = reservations(db, now)
        prior = held.pop(key, None)
        local_reader = bool(prior and prior.get("local_reader"))
        if confirming and reading and not (all_.offers[here]["takes"] or all_.offers[here]["reader_slots"] or local_reader):
            raise Stays("it takes no agents of others")
        if request and request.get("asked"):
            if _previous(migration_view.kept(db, "placed").get("placed", ()), request):
                raise Stays("this request already has a decision")
            if _previous(held.values(), request):
                raise Stays("this request is still being placed")
        pending = promises(ratings, held.values())
        if reading:
            readers.update(row["to"] for row in held.values() if row["reader"])
        offers: list[tuple[tuple[Rank, int, str], _Choice]] = []
        crowded: dict[str, str] = {}
        for one in choices:
            where = one.machine
            said = all_.offers[where]
            slots = said.get("reader_slots", 0)
            if reading and slots and readers[where] >= slots:
                continue
            target = one.target
            amount = used(said, target["providerInstanceId"], target["model"], now)
            if amount is None or amount >= _account_limit(reading, continuing):
                continue
            near = bool(request and not request["auto"] and where == here)
            count = runs[where] + pending[where]
            pressure = max(
                one.pressure,
                load(said, count, helper_at=now if reading or helper else None),
            )
            if why := room(said, ratings[where], count, pending[where], pressure):
                if confirming:
                    reason = f"the receiving machine has no room ({why})"
                    if reading and not continuing and ratings[where].get("cpu_limit") and (not prior or prior["reader"] and prior["to"] == where):
                        raise _NoRoom(reason)
                    raise Stays(reason)
                crowded[where] = why
                continue
            order = rank(
                said,
                count,
                amount,
                rating=ratings[where],
                pending=pending[where],
                owner=one.owner,
                preferred=one.preferred,
                nearby=near,
                measured=pressure,
            )
            offers.append(
                (
                    (order, one.priority, where),
                    one._replace(pressure=pressure),
                )
            )
        if not offers:
            if crowded:
                detail = f" ({next(iter(crowded.values()))})" if len(choices) == 1 else ""
                raise _NoRoom(f"No eligible machine can keep enough headroom for this start{detail}. Wait for room and retry.", crowded)
            raise Stays("no eligible machine has enough headroom or a free place for this model")
        best = min(offers, key=lambda row: (row[1].priority if reading else 0, row[0]))[1]
        if prior and not request and (prior["to"] != best.machine or prior["reader"] != reading):
            raise Stays("another launch already holds this place")
        held[key] = {
            "at": now,
            "to": best.machine,
            "host": ratings[best.machine].get("host_id"),
            "reader": reading,
            "local_reader": local_reader if confirming else reading and best.machine == here,
            **{k: request[k] for k in ("thread", "tool", "asked") if request},
        }
        neighbours_list.keep(db, now, reservations=held)
        if ticket is not None:
            ticket.before, ticket.after = prior, held[key]
        return best


def exhausted(said: Row, instance: str, model: str, now: float) -> bool:
    return used(said, instance, model, now) == 100


def reserve_research(config: paths.HarnessPaths, world: World, order: Row, now: float, key: str) -> None:
    here, thread = order["issuer"]
    request = {"thread": thread, "tool": order["tool"], "asked": order["request"], "auto": True}
    choice = _Choice(order["destination"], order["project"], order["selected"])
    _reserve(config, world, here, [choice], now, key, request=request, helper=order["tool"] == DELEGATE)


def _binding(config: paths.HarnessPaths, wish: start_provider.Preference | None = None) -> str:
    try:
        places_files.rules(config)
    except places_files.InvalidRule as exc:
        return host.setting_error("host.toml", exc.key)
    except HarnessError as exc:
        return host.setting_error("host.toml", exc.detail.get("key"), exc.detail.get("reason"))
    return (wish or start_provider.read(config, time.time())).trouble


def trouble(config: paths.HarnessPaths, *, wish: start_provider.Preference | None = None) -> str:
    from harness_core import roster_advice

    if why := _binding(config, wish):
        return why
    try:
        roster_advice.validate(config, time.time())
    except HarnessError as exc:
        return roster_advice.config_reason(exc)
    return ""


def local_limits(config: paths.HarnessPaths, *, writers: bool = False) -> Row:
    from harness_core import goes_on, limits_read

    snapshot = Catalog()
    ready = snapshot.ready()
    result = {
        "providers": ready,
        **limits_read.said(snapshot, ready, state=config.state),
    }
    try:
        result["limits"] = goes_on.limits()
        result["recorded"] = True
    except neighbours.broken():
        result["recorded"] = False
    if writers:
        from harness_core import roster_advice

        result["fresh"] = {}
        why = _binding(config)
        if not why:
            try:
                result["fresh"] = roster_advice.placement_targets(snapshot)
            except HarnessError as exc:
                if exc.code != "roster_config_invalid":
                    raise
                why = roster_advice.config_reason(exc)
        result["trouble"] = why
    return result


def _local_sample(config: paths.HarnessPaths, all_: World, here: str) -> None:
    if own := all_.offers.get(here):
        with suppress(*neighbours.broken(), LookupError, TypeError):
            sample = machine_sample.cached(config)
            if sample and sample["at"] >= own.get("host", {}).get("at", 0):
                all_.offers[here] = own | {"host": sample}


def offered_limits(config: paths.HarnessPaths) -> Row:
    said, now = local_limits(config, writers=True), time.time()
    said.pop("recorded")
    for (provider, model), (at, reset) in said.pop("limits", {}).items():
        windows = said["capacity"].get(provider, {}).get(model)
        if windows is not None and 0 < at <= now < reset and at >= said["read"].get(provider, 0):
            windows.append([100, reset])
    return said


def current(config: paths.HarnessPaths, all_: World, here: str) -> None:
    if own := all_.offers.get(here):
        updates = local_limits(config) if not own.get("capacity") else {}
        if host.settings(config).get("listener", {}).get("light") is True:
            updates["last"] = True
        all_.offers[here] = own | updates
        _local_sample(config, all_, here)


def admit(
    config: paths.HarnessPaths,
    target: Row,
    now: float,
    *,
    reservation: str,
    reading: bool = False,
    continuing: bool = False,
    expected: str = "",
    native: str = "",
    physical: object = None,
    helper: bool = False,
    allow_busy: bool = False,
    allow_full: bool = False,
    pinned: bool = False,
    writer_target: Row | None = None,
    research: Row | None = None,
) -> Row | None:
    if not reservation or len(reservation) > 80:
        raise Stays("it needs a placement reservation")
    wish = start_provider.read(config, now)
    if not reading and (why := trouble(config, wish=wish)):
        raise Stays(why)
    if research is None and wish.all_projects and (reading or not pinned) and target.get("providerInstanceId") != wish.provider:
        raise Stays(f"only {wish.provider} may start automatically here")
    with neighbours.opened(config.state) as db:
        if not db:
            raise Stays("no list of machines here")
        here = migration_view.kept(db, "here").get("here", {}).get("id", "")
        all_ = neighbours_list.placement(db)
    if not here or (expected and expected != here) or not all_.offers.get(here):
        raise Stays("the receiving machine cannot verify its offer")
    if research is not None:
        from harness_core import start_roles

        if reading or pinned or native or (research.get("target") != target and target.get("providerInstanceId") != wish.provider):
            raise Stays("the research order is inconsistent")
        start_roles.receive(config, wish, here, all_, research)
    _local_sample(config, all_, here)
    try:
        rules = places_files.rules(config)
    except HarnessError as error:
        raise Stays("the receiving machine cannot read host.toml") from error
    if not rules.take and not reading:
        raise Stays("it takes no agents of others")
    sample = dict(all_.offers[here].get("host", {}))
    disk = neighbours_place.disk_room(config)
    if disk < 0:
        raise Stays("the receiving machine cannot measure the backing volume")
    limits = places_linked.native_models(config) if native else local_limits(config, writers=not reading and ("options" in target or writer_target is not None))
    if not reading and (why := limits.get("trouble")):
        raise Stays(why)
    if native and (limits.get("environmentId") != native or not _offered(limits, target, now)):
        raise Stays("the native T3 environment or model is unavailable")
    if native and not physical:
        raise Stays("the native host measurements are unavailable")
    said = all_.offers[here] = (
        all_.offers[here]
        | limits
        | {
            "reader_slots": rules.reader_slots,
            "agent_cores": machine_sample.agent_cores(),
            "takes": rules.take,
            "disk": disk,
            "host": sample,
        }
    )
    if physical is not None:
        said = all_.offers[here] = places_linked.constrained(said, physical, now)
    sample = machine_table.fields(said.get("host"))
    at = machine_table.reading_time(sample.get("at"), now)
    if at and now - at < machine_sample.STALE:
        for resource in ("memory", "disk"):
            free = machine_table.number(sample.get(f"{resource}_free_gb"))
            if free is not None and (free < said[resource] or (resource == "memory" and said[resource] < 0)):
                said[resource] = int(free)
    if why := neighbours_place.resources(all_, here, now):
        raise Stays(why)
    if research is not None and target == research["target"] and not offers_exact(said, target, now):
        target = writer(said, wish.provider, now, required=True)
        if not target:
            raise Stays("no research model is available")
    if writer_target is not None and (why := fitting(said, writer_target, now, swaps=False)[1]):
        raise Stays(why)
    if not reading and "options" in target and target not in said["fresh"].get("writer", ()) and not _offered(said, target, now):
        raise Stays("the receiving machine no longer offers this writer")
    if why := account(
        said,
        target["providerInstanceId"],
        target["model"],
        now,
        _account_limit(reading, continuing),
    ):
        raise Stays(why)
    _reserve(
        config,
        all_,
        here,
        [_Choice(here, "", target)],
        now,
        reservation,
        reading=reading,
        continuing=continuing,
        confirming=True,
        helper=helper,
        allow_busy=allow_busy,
        allow_full=allow_full,
    )
    return target if research is not None else None


def still(config: paths.HarnessPaths, target: Row, now: float, *, reservation: str, continuing: bool = False, physical: object = None) -> str:
    try:
        admit(config, target, now, reservation=reservation, reading=True, continuing=continuing, physical=physical)
    except _NoRoom as no:
        return Headroom(str(no))
    except Stays as no:
        return str(no)
    except (KeyError, TypeError, *neighbours.broken()):
        return "could not verify the receiving machine's capacity"
    return ""


def confirm_ticket(config: paths.HarnessPaths, key: str, model: Mapping[str, object], now: float, physical: object) -> None:
    with neighbours.opened(config.state) as db:
        if not db:
            raise Stays("no current machine readings")
        here = migration_view.kept(db, "here").get("here", {}).get("id", "")
        world = neighbours_list.placement(db)
    if not here or not world.offers.get(here):
        raise Stays("no current local offer")
    current(config, world, here)
    if physical is not None:
        world.offers[here] = places_linked.constrained(world.offers[here], physical, now)
    if why := neighbours_place.resources(world, here, now):
        raise Stays(why)
    world.offers[here] |= local_limits(config, writers=True)
    target = start_provider.requested({"modelSelection": model}, False)
    if why := fitting(world.offers[here], target, now, swaps=False)[1]:
        raise Stays(why)
    _reserve(config, world, here, [_Choice(here, "", target)], now, key, confirming=True)


def remote_project(
    config: paths.HarnessPaths,
    all_: World,
    here: str,
    projects: Mapping[str, Row],
    model: Row,
    now: float,
    provider: str = "",
    *,
    pinned: bool = False,
    reservation: str = "",
) -> tuple[str, Row]:
    wish = start_provider.read(config, now)
    if wish.all_projects:
        provider = wish.provider
    with neighbours.opened(config.state) as db:
        if not db:
            raise Stays(f"There is no list of machines here. {_AGAIN}")
        ways = {m: name for m, name in db.execute("SELECT id, name FROM lines WHERE problem = ''")}
        ids = neighbours_identity.kept(db, "offer").get("offer", {}).get("ids", {})
    stores = {id_: Path(path) for path, id_ in ids.items()}
    peers = machines.load(config)
    wanted = start_provider.requested({"modelSelection": model}, False)
    choices: dict[str, _Choice] = {}
    nots: dict[str, str] = {}
    for machine, project in projects.items():
        offered = all_.offers.get(machine, {})
        title = all_.machines[machine][0] if machine in all_.machines else machine
        peer = peers.get(ways.get(machine, ""))
        if not offered.get("takes"):
            nots[title] = "it takes no agents of others"
            continue
        if why := neighbours_place.why_not(all_, machine, here, project["repos"], now, writing=True):
            nots[title] = why
            continue
        if not peer:
            nots[title] = "it is not reached from here"
            continue
        shut = machines.exclusions(config, peer)
        if any(not machines.permits(shut, stores.get(k)) for k in project["repos"]):
            nots[title] = "by the settings here it gets nothing of this project"
            continue
        if provider:
            target = writer(offered, provider, now, model.get("instanceId", ""), required=wish.all_projects)
            why = "" if target else "no eligible writer is available"
        else:
            target, why = fitting(offered, wanted, now, swaps=not pinned)
        if why:
            nots[title] = why
        if not target:
            continue
        choices[machine] = _Choice(
            machine,
            project["id"],
            target,
            owner=target["providerInstanceId"] == provider if provider else target["model"] == wanted["model"],
        )
    key = reservation or places_trip.key(now)
    end = time.monotonic() + places_trip.TRIP_S
    while choices and (left := end - time.monotonic()) > 0:
        ticket = _TicketReservation(key)
        first = {k: one for k, one in choices.items() if provider or one.target == wanted} or choices.copy()
        try:
            best = _reserve(config, all_, here, list(first.values()), now, key, ticket=ticket)
        except Stays as no:
            crowded = no.machines if isinstance(no, _NoRoom) else {}
            nots |= {all_.machines[k][0]: crowded.get(k) or str(no) for k in first}
            choices = {k: one for k, one in choices.items() if k not in first}
            continue
        name = ways[best.machine]
        asked: Row = {
            "project": best.project,
            "key": places_trip.key(now),
            "reservation": key,
            "destination": best.machine,
            "physical": all_.offers[best.machine].get("physical"),
            "target": _told(all_.offers[best.machine], best.target, now),
            "writer": best.target,
            "v": places_trip.ROOT,
            "branch": "",
            "start": {},
            "repos": projects[best.machine]["repos"],
        }
        try:
            scope = _writer_scope(name, peers[name], all_.offers[best.machine], projects[best.machine])
            _confirm_writer(config, here, best.machine, best.project, scope)
            places_trip.go(
                config,
                name,
                machines.reach(peers[name]),
                asked,
                {},
                places_files.Parcel([], [], [], {}),
                left,
            )
            _confirm_writer(config, here, best.machine, best.project, scope)
            chosen = model if best.target == wanted else start_provider.model(best.target)
            return best.machine, chosen
        except (Stays, *neighbours.broken(), LookupError, TypeError) as exc:
            why = str(exc) if isinstance(exc, (shared.No, Stays)) else neighbours_place.NO_RETURN
            nots[all_.machines[best.machine][0]] = why.removeprefix(f"{name} says: ").removeprefix(f"{name}: ")
            ticket.undo(config)
            del choices[best.machine]
    nots |= {all_.machines[k][0]: "no time left to check it" for k in choices}
    what = f"a writer with {provider}" if provider else _label(wanted) + _OR_OTHER * (not pinned)
    raise Stays(_none(what, nots, _AGAIN))


@dataclass(frozen=True)
class Place:
    machine: str = ""
    project: str = ""
    target: Row = field(default_factory=dict[str, Any])
    why: str = ""
    reservation: str = ""


def reader(
    config: paths.HarnessPaths,
    repo: str,
    *,
    prefer: Row,
    provider: str,
    models: Sequence[Sequence[Any]],
    barred: Collection[str],
    avoid: Mapping[tuple[str, str], float],
    now: float,
    clock: Callable[[], float] | None = None,
    project: str = "",
    continuing: bool = False,
) -> Place:
    from harness_core import catalog

    wish = start_provider.read(config, now)
    unavailable = Place(why=f"waiting for an eligible {wish.provider} reader") if wish.all_projects else Place()
    if not repo:
        return Place(why="the repository is unknown")
    try:
        with neighbours.opened(config.state) as db:
            if not db:
                return Place(why="no list of machines yet")
            kept = neighbours_identity.kept(db, "here", "offer")
            here = kept["here"]["id"]
            all_ = neighbours_list.placement(db)
            ways = {m: name for m, name in db.execute("SELECT id, name FROM lines WHERE problem = ''")}
        stores = {id_: Path(path) for path, id_ in kept["offer"]["ids"].items()}
        _local_sample(config, all_, here)
        home = all_.offers.get(here, {})
        local = [p for p in home.get("projects", ()) if repo in p["repos"] and stores.keys() >= set(p["repos"])]
        local = [p for p in local if p["id"] == project] or local
        if len(local) != 1:
            return Place(why="the repository does not identify one project here")
        wanted = set(local[0]["repos"])
        all_.offers[here] = {
            **home,
            **local_limits(config, writers=True),
            "reader_slots": places_files.rules(config).reader_slots,
        }
        peers = places_linked.routes(config, all_, ways)
        if clock is not None:
            now = clock()
        chosen: list[_Choice] = []
        for machine, said in all_.offers.items():
            if not said or not (machine == here or said.get("takes") or said.get("reader_slots")):
                continue
            if machine != here:
                peer = peers.get(ways.get(machine, ""))
                if not peer:
                    continue
                shut = machines.exclusions(config, peer)
                if any(not machines.permits(shut, stores.get(k)) for k in wanted):
                    continue
            why = neighbours_place.resources(all_, here, now) if machine == here else neighbours_place.why_not(all_, machine, here, wanted, now)
            if why:
                continue
            matched = local[0] if machine == here else neighbours_place.project_of(said, wanted)
            if not matched or set(matched["repos"]) != wanted:
                continue
            fresh = said.get("fresh", {})
            offered = fresh.get("readers") or fresh.get("review", ())
            for row in offered:
                instance, model = row["providerInstanceId"], row["model"]
                if (wish.all_projects and instance != wish.provider) or instance in barred or ("", instance) in avoid or (machine, "") in avoid:
                    continue
                if (since := avoid.get((machine, instance))) is not None:
                    checked = said.get("read", {}).get(instance, 0)
                    slug = version_key(model)
                    failed, _ = said.get("limits", {}).get((instance, slug), (0, 0))
                    if not since < checked <= now or failed >= checked:
                        continue
                    windows = said.get("capacity", {}).get(instance, {}).get(slug, ())
                    if not windows or any(not reset for _, reset in windows):
                        continue
                named = (
                    prefer.get("providerInstanceId") == instance
                    and prefer.get("model") == model
                    and prefer.get("environmentId", machine) == machine
                    and prefer.get("projectId", matched["id"]) == matched["id"]
                )
                if continuing and not named:
                    continue
                lines = row.get("lines", ("default", catalog.model_line(model)))
                fits = [spec for spec in models if spec[0] == instance and (spec[1] == model or spec[2] in lines)]
                if not fits or not all(spec[3] for spec in fits):
                    continue
                spec = next((x for x in fits if x[1] == model), fits[0])
                same = instance == provider
                level, options = spec[4:]
                requested: Row = prefer.get("options", {}) if named else {}
                options = {**options, **requested}
                if "tiers" not in row:
                    options = {**row.get("options", {}), **options}
                elif not _effort_offered(row, requested):
                    continue
                elif row["effort"] not in requested:
                    options = catalog.reader_options(options, level, row, same)
                    if options is None:
                        continue
                target = {
                    "providerInstanceId": instance,
                    "model": model,
                    "options": options,
                }
                chosen.append(
                    _Choice(
                        machine,
                        matched["id"],
                        target,
                        priority=0 if named else 2 if same else 1,
                        owner=wish.covers(wanted) and instance == wish.provider,
                    )
                )
        if not chosen:
            return unavailable
        key = places_trip.key(now)
        choice = _reserve(config, all_, here, chosen, now, key, reading=True, continuing=continuing)
        return Place(choice.machine, choice.project, choice.target, reservation=key)
    except _NoRoom as no:
        return Place(why=str(no))
    except Stays:
        return unavailable
    except (TypeError, KeyError, *neighbours.broken()):
        return Place(why="could not verify the project or the offered readers")


def _helper_model(target: Row, parent: Row) -> Row:
    own = parent.get("instanceId")
    instance = target.get("providerInstanceId")
    if driver := target.get("driverKind"):
        kinds = Catalog().instances
        matches = [key for key, kind in kinds.items() if kind == driver]
        if not instance:
            instance = own if own in matches else matches[0] if len(matches) == 1 else None
        if instance not in matches:
            raise _Unknown("it is unclear which provider should run the helper")
    instance = instance or own
    name = target.get("model") or (parent.get("model") if instance == own else None)
    if not instance or not name:
        raise _Unknown("the helper has no known provider and model")
    return {"instanceId": instance, "model": name, "options": target.get("options", parent.get("options", {}) if instance == own else {})}


def _local_project(all_: World, here: str, requested: str) -> str:
    mine = all_.offers[here]
    if any(one["id"] == requested for one in mine["projects"]):
        return requested
    matches = {tuple(sorted(one["repos"])) for offer in all_.offers.values() for one in offer.get("projects", ()) if one["id"] == requested}
    if len(matches) == 1:
        local, why = neighbours_place.match(mine, matches.pop())
        if local:
            return str(local["id"])
        raise _Unknown(why.replace("there", "here"))
    raise _Unknown("the named project cannot be matched here")


def _place(
    config: paths.HarnessPaths,
    order: _Order,
    thread: str,
    all_: World,
    ways: Mapping[str, str],
    missing: list[str],
    request: Row,
    wish: start_provider.Preference = start_provider.Preference(),
) -> Row:
    from harness_core import goes_on, parity

    call, strategy, route, worktree, parent, here, now, end, pinned, writes, binds, ticket = order
    after = _AGAIN if ticket else _FRESH_CHOICE
    rules = places_files.rules(config)
    own, model = threads.about(thread)
    wish = start_provider.for_call(wish, call, model.get("instanceId", ""), pinned=pinned)
    wanted = str((strategy if parent else call).get("projectId") or own)
    auto = route == machines.AUTO
    writing = _writes(call, parent is not None)
    if auto:
        current(config, all_, here)
    else:
        _local_sample(config, all_, here)
    provider = wish.provider if wish.all_projects or any(p["id"] == wanted and wish.covers(p["repos"]) for p in all_.offers[here]["projects"]) else ""
    note = differs(wish, call, parent is not None, model.get("instanceId", "")) if provider and not ticket else ""
    if provider and (note or binds and not wish.required):
        provider, wish = "", start_provider.Preference()
    if parent and (strategy.get("model") or not provider):
        model = _helper_model(strategy, model)
    elif not parent:
        model = call.get("modelSelection") or model
    instance, name = str(model.get("instanceId", "")), str(model.get("model", ""))
    if not provider and (not instance or not name):
        raise _Unknown("the model is unknown")
    all_.offers[here] |= local_limits(config, writers=True)
    request["note"] = " ".join(filter(None, (note, _BLIND if writes and all_.offers[here].get("recorded") is False else "")))
    amount = used(all_.offers[here], instance, name, now)
    ratings = machine_table.by_destination(all_.offers, now)
    reroute = bool(request.get("redirect")) or amount == 100 or ratings[here]["state"] == "full"
    checked = writes and not provider
    stops = checked or writes and wish.required
    swaps = checked and not binds and not goes_on.stays(call.get("title", ""))
    unread = f"the usage of {instance} {name} is unknown"
    if amount is None and not provider and not reroute and not checked:
        raise _Unknown(unread)
    chosen_model = start_provider.requested(call, bool(parent), instance)
    if (reroute or checked) and not chosen_model.get("model"):
        chosen_model = start_provider.requested({"modelSelection": model}, False)
    if reroute and not request.get("redirect"):
        request["redirect"] = f"{instance} has no room here." if amount == 100 else "This machine is full."
    if parent and wanted != own and not (auto and not worktree):
        raise Stays("the helper names a different project")
    mine = next((one for one in all_.offers[here]["projects"] if one["id"] == wanted), None)
    projects = dict(threads.for_work()[0])
    folder = projects.get(wanted)
    if not mine or not folder or not mine["repos"]:
        raise _Unknown("the project has no confirmed repository identity")
    ids = {*mine["repos"]}
    runs = processor_counts(all_, now, ratings, running(all_))
    stores: dict[str, Path] = {}
    repos = places_trip.repositories(config, Path(folder), stores) if ids else {}
    ways = dict(ways)
    peers = places_linked.routes(config, all_, ways)
    if parent and (repos.keys() != ids or len(ids) != len(mine["repos"])):
        raise _Unknown("the repositories of the parent are unclear")
    if worktree and not parent:
        request.update(neighbours_place.cached_start(config, repos.values(), strategy, now))
        if (copy := request.get("copy", "")) and not copy.startswith("origin/"):
            strategy = strategy | {"baseRef": copy, "startFromOrigin": False}
        elif not copy and (line := neighbours_place.local_name(mine, {parity.store(repo).resolve() for repo in repos.values()}, strategy, now)):
            request["warning"] = line
    choices: dict[str, Row] = {}
    target = {"providerInstanceId": instance, "model": name}

    resets: list[float] = []
    targets: dict[str, Row] = {}
    lacks: dict[str, str] = {}

    def limit(said: Row, where: str) -> str:
        if checked:
            target, why = fitting(said, chosen_model, now, swaps=swaps)
            lacks.pop(where, None)
            if why:
                lacks[where] = why
            if target:
                targets[where] = target
                return ""
            return why
        if provider or reroute:
            selected = _same(said, chosen_model, now, provider if wish.required else "") if reroute else {}
            if not selected and (wish.all_projects or not reroute or not goes_on.stays(call.get("title", ""))):
                selected = writer(said, provider, now, "" if reroute else instance, chosen_model, required=wish.required)
            if not selected:
                lacking = no_start(said, provider, "", {}, now) if wish.required else ""
                return lacking or "no eligible writer is available"
            targets[where] = selected
            return ""
        why = account(said, instance, name, now)
        if why and (amount := used(said, instance, name, now)) is not None and amount >= FULL:
            if until := _until(said, instance, name, FULL):
                resets.append(until)
        return why

    def pressure(k: str) -> float:
        return load(all_.offers[k], runs[k], helper_at=now if parent else None)

    def cannot(id_: str) -> str:
        said = all_.offers.get(id_, {})
        if id_ == here:
            if why := neighbours_place.resources(all_, here, now):
                return why
            if why := limit(said, id_):
                return why
            choices[id_] = mine
            return ""
        else:
            if not ids:
                return "there is no repository identity to match on another machine"
            peer = peers.get(ways.get(id_, ""))
            if not peer:
                return "it is not reached from here"
            if said.get("native") and (parent or not worktree or len(ids) != 1):
                return "native T3 needs a clean single-repository worktree"
            if not said.get("takes"):
                return "it takes no agents of others"
            shut = machines.exclusions(config, peer)
            allowed = {k for k in repos if machines.permits(shut, stores.get(k))}
        wanted = allowed if parent else ids
        if why := neighbours_place.why_not(all_, id_, here, wanted, now, writing=writing):
            return why
        project = neighbours_place.project_of(said, wanted)
        assert project
        its = project["repos"]
        if id_ in all_.routes and (set(its) != ids or ids != allowed):
            return "the available repositories differ on this destination"
        if parent and worktree and sorted(its) != sorted(allowed):
            if absent := allowed - set(its):
                return f"{', '.join(repos[k].name for k in sorted(absent))} not there"
            return "it has a different set of repositories"
        if (provider and not wish.covers(its)) or ids.intersection(its) - allowed:
            return "by the settings here it gets nothing of this project"
        if why := limit(said, id_):
            return why
        choices[id_] = project
        return ""

    nots = {id_: why for id_ in all_.machines if (why := cannot(id_))}
    typed = chosen_model if chosen_model.get("model") else start_provider.requested({"modelSelection": model}, False)
    silent = not auto and bool(typed) and _unlimited(all_.offers[here], typed, now) and instance not in goes_on.reserved_for_readers()
    untold = checked and silent

    def refused() -> str:
        whys = {all_.machines[k][0]: why for k, why in (lacks | nots).items()} | dict.fromkeys(missing, "unreachable")
        if provider:
            rule, exception = _required(wish)
            return _none(provider, whys, f"No other provider may start, because {rule}. {after if ticket else exception}")
        return _none(_label(chosen_model) + _OR_OTHER * swaps, whys, after)

    def barred() -> str:
        if not writes or untold:
            return ""
        if provider and not wish.required:
            return "" if silent or not typed else fitting(all_.offers[here], typed, now, swaps=False)[1]
        if here in nots or targets.get(here, typed) != typed:
            return nots.get(here) or lacks.get(here) or _required(wish)[0]
        return ""

    def bar() -> None:
        if why := barred():
            request["barred"] = f"This machine cannot start {_label(typed)} ({why}), so nothing starts. {after}"

    bar()

    def stays(local: bool, different: bool = False) -> Row:
        reasons = [f"{all_.machines[k][0]}: {why}" for k, why in nots.items()]
        reasons.extend(f"{name}: unreachable" for name in missing)
        why = "it is the best available place" if local else "no machine can take it"
        if reasons:
            why += " (" + "; ".join(reasons) + ")"
        return {
            "to": here if local else "",
            "why": why,
            "different": different,
            "until": min(resets, default=0.0),
            "place": all_.machines[here][0],
            **({"refused": refused()} if stops and not local else {}),
        }

    prepared: places_files.Parcel | None = None
    starts: dict[str, str] = {}
    different = False
    while choices:
        if time.monotonic() >= end:
            raise Stays("no time left to confirm a place")
        first = {k: p for k, p in choices.items() if checked and targets[k] == chosen_model} or choices
        if checked and first is choices and untold:
            raise _Unknown(unread)
        others = auto or provider or checked and (here not in choices or targets[here] != chosen_model)
        candidates = [
            _Choice(
                k,
                p["id"],
                targets.get(k, target),
                preferred=bool(provider and targets[k]["providerInstanceId"] == provider) if reroute else bool(provider and targets[k] == chosen_model),
                owner=targets[k]["model"] == name if reroute or checked else bool(provider and targets[k]["providerInstanceId"] == provider),
            )
            for k, p in first.items()
        ]
        try:
            choice = _reserve(
                config,
                all_,
                here,
                candidates,
                now,
                request["reservation"],
                request=request,
                helper=bool(parent),
                ratings=ratings,
            )
        except _NoRoom as no:
            if not stops:
                raise
            nots.update(no.machines)
            choices = {k: p for k, p in choices.items() if k not in first}
            continue
        best = choice.machine
        if checked and choice.target != chosen_model and not request.get("redirect"):
            instead = {"redirect": f"No machine can start {_label(chosen_model)} now."}
        else:
            instead = {}
        warning = ""
        if provider and not choice.owner and not reroute:
            warning += f"{provider} is unavailable for this start. "
        if best == here:
            latest = local_limits(config, writers=bool(provider or reroute or checked))
            if not (provider or reroute or checked) and used(latest, instance, name, now) is None:
                raise _Unknown(unread)
            if why := limit(latest, here):
                nots[best] = why
                bar()
                del choices[best]
                continue
            if (provider or reroute or checked) and targets[here] != choice.target:
                all_.offers[here] = all_.offers[here] | latest
                continue
            return (
                stays(True, different)
                | instead
                | {
                    "warning": warning + request.get("warning", ""),
                    "selected": targets.get(here) if provider or reroute or instead else None,
                }
            )
        try:
            if prepared is None:
                checkout = Path(parent["folder"]) if parent else None
                prepared = places_files.named(
                    str(call.get("task" if parent else "message") or ""),
                    Path(folder),
                    repos.values(),
                    Path.home(),
                    rules.shut,
                    checkout=checkout or (Path(folder) if auto else None),
                    auto=auto,
                    look=places_files.Look(
                        {os.path.realpath(path) for path in projects.values()},
                        min(end, time.monotonic() + places_files.LOOK_S),
                    ),
                )
            if worktree and not parent and not starts:
                needed = {k for peer, project in choices.items() if peer != here for k in project["repos"]}
                starts = _starts({k: repo for k, repo in repos.items() if k in needed}, strategy, end)
            scope = _writer_scope(ways[best], peers[ways[best]], all_.offers[best], choices[best], mine) if writing else None
            change, parcel = _send(
                config,
                order,
                ways[best],
                peers[ways[best]],
                all_.offers[best],
                best,
                choices[best],
                Path(folder),
                repos,
                model,
                prepared,
                starts,
                request["reservation"],
                selected=choice.target if (_offered(all_.offers[best], choice.target, now) if checked else provider or reroute) else None,
                wanted=choice.target if checked else None,
                writer_scope=scope,
            )
            line = _line(
                all_,
                here,
                best,
                runs,
                str(strategy.get("baseRef") or ""),
                bool(parcel.files or parcel.own) and not parcel.skipped,
                helper=bool(parent),
                worktree=worktree,
            )
            if request.get("redirect") or instead:
                line = f"Using {_label(choice.target)} on {all_.machines[best][0]}."
            omitted = parcel.omissions()
            line = screen.line(line, HINT - len(omitted)) + omitted
            if scope:
                request["writer_scope"] = scope
            return {"to": best, "why": "", "change": change, "line": warning + line, **instead}
        except places_trip.Busy as busy:
            nots[best] = str(busy)
        except places_trip.Different as no:
            different = True
            if not others:
                return {
                    "to": "",
                    "why": str(no),
                    "different": pressure(best) < pressure(here),
                }
            nots[best] = "T3 would start the helper from a different commit"
        except (Stays, shared.No, HarnessError, OSError) as exc:
            if not others:
                raise
            why = str(exc) if isinstance(exc, (Stays, shared.No)) else "could not check the project"
            nots[best] = why.removeprefix(f"{ways[best]} says: ").removeprefix(f"{ways[best]}: ")
        del choices[best]
    if untold:
        raise _Unknown(unread)
    return stays(False, different)


def _send(
    config: paths.HarnessPaths,
    order: _Order,
    name: str,
    peer: Mapping[str, Any],
    offer: Row,
    best: str,
    project: Row,
    folder: Path,
    repos: Mapping[str, Path],
    model: Row,
    prepared: places_files.Parcel,
    starts: Mapping[str, str],
    reservation: str,
    *,
    selected: Row | None,
    wanted: Row | None,
    writer_scope: Row | None,
) -> tuple[Row, places_files.Parcel]:
    call, strategy, _, worktree, parent, here, now, end, pinned, *_ = order
    its = set(project["repos"])
    parcel = prepared.for_peer(repo for k, repo in repos.items() if k not in its)
    repos = {k: repo for k, repo in repos.items() if k in its}
    field = "task" if parent else "message"
    text = str(call.get(field) or "")
    checkout = Path(parent["folder"]) if parent else None
    asked: Row = {
        "project": project["id"],
        "key": places_trip.key(now),
        "reservation": reservation,
        "destination": best,
        "pinned": pinned,
        "target": selected or {"providerInstanceId": model["instanceId"], "model": model["model"]},
        **({"writer": wanted} if wanted else {}),
    }
    if not worktree:
        asked.update(v=places_trip.ROOT, start={}, branch="", repos=list(repos))
        if parent:
            asked["helper"] = True
    elif parent and checkout:
        asked |= places_trip.for_helper(folder, repos, checkout, parent["branch"])
        asked.update(caller=here, root=str(folder.resolve()))
    else:
        asked["branch"] = str(strategy.get("branch") or "")
        asked["start"] = {k: starts[k] for k in repos}
    places_linked.check(best)
    way = machines.reach(peer)
    native = offer.get("native")
    if offer.get("physical"):
        asked["physical"] = offer["physical"]
    if native or peer.get("limited"):
        if parcel.files or parcel.own or parcel.folders or parcel.settings or places_files.has_secret(text.encode()):
            raise Stays("this destination accepts code only")
        if native:
            from harness_core import places_native

            repo, folder = next(iter(repos.items()))
            approved = places_native.project(
                way, best, repo, folder.name, project=project["id"], base=starts[repo], branch=asked["branch"], timeout=end - time.monotonic()
            )
            asked.update(native=best, destination=native, physical=approved["physical"])
    if writer_scope:
        _confirm_writer(config, here, best, project["id"], writer_scope)
    left = min(places_trip.TRIP_S, end - time.monotonic())
    if left <= 0:
        raise Stays("there was no time left to check the project")
    came = places_trip.go(config, name, way, asked, repos, parcel, left)
    places_linked.check(best)
    if time.monotonic() >= end:
        raise Stays("there was no time left to confirm the transfer")
    destination = {"environmentId": best, "projectId": project["id"]}
    change: Row
    if parent:
        if selected:
            strategy = start_provider.apply(call, selected, True)["target"]
        change = {"target": strategy | destination}
    else:
        begin = {"baseRef": came["base"], "startFromOrigin": False} if worktree else {"type": "root"}
        change = {
            **destination,
            "modelSelection": start_provider.model(selected) if selected else model,
            "workspaceStrategy": strategy | begin,
        }
    if text and (there := places_files.there(text, parcel, str(came["home"]))) != text:
        change[field] = there
    return change, parcel


def _count(all_: World, runs: Counter[str], id_: str) -> str:
    many = f"{runs[id_]} agent{'s' * (runs[id_] != 1)}"
    return f"{many} on {all_.offers[id_]['cores']} cores"


def _line(
    all_: World,
    here: str,
    to: str,
    runs: Counter[str],
    ref: str,
    files_: bool,
    *,
    helper: bool,
    worktree: bool,
) -> str:
    counts = f"{_count(all_, runs, to)} there, {_count(all_, runs, here)} here"
    name = all_.machines[to][0]
    if helper:
        where = "" if worktree else " It works in the project's main folder there, outside your checkout."
        return (
            f"The helper goes to {name} ({counts})"
            f"{' with the files your task names' * files_}.{where} T3 returns its answer here. Keep its taskId for status or cancellation."
        )
    start = f"from the same commit as here ({ref or 'the main line'})" if worktree else "in the project's main folder"
    return f"The thread goes to {name} ({counts}). It starts {start}{' with the named files' * files_}. Use environmentId {to} for follow-ups."


def _starts(repos: Mapping[str, Path], strategy: Row, end: float) -> dict[str, str]:
    until = min(end, time.monotonic() + FETCH_S)
    ref = str(strategy.get("baseRef") or "")
    origin = strategy.get("startFromOrigin") is not False

    def start(repo: Path) -> str:
        with _FETCH_END.set(until):
            return _commit(repo, ref, origin)

    with ThreadPoolExecutor() as pool:
        return dict(zip(repos, pool.map(start, repos.values()), strict=True))


def _commit(repo: Path, ref: str, origin: bool) -> str:
    branch = ref.removeprefix("refs/heads/").removeprefix("origin/")
    tried = [ref] if ref else []
    if origin:
        far = f"refs/remotes/origin/{branch}" if branch else "refs/remotes/origin/HEAD"
        if branch:
            tip, cached = neighbours_place.origin_tip(repo, branch)
            if cached:
                return tip
            if tip:
                _fetch(repo, branch)
        tried = [far, *tried]
    for one in (*tried, "HEAD"):
        if said := places_trip.resolve_ref(repo, one):
            return said
    raise Stays(f"{repo.name} has no commit yet")


def _fetch(repo: Path, branch: str) -> None:
    ask = (
        "git",
        "-C",
        str(repo),
        "fetch",
        "--quiet",
        "--no-tags",
        "--no-write-fetch-head",
        "--no-auto-maintenance",
    )
    until = min(_FETCH_END.get(), time.monotonic() + FETCH_S)
    if time.monotonic() >= until:
        return
    with suppress(OSError, subprocess.SubprocessError):
        process = subprocess.Popen(
            [*ask, "origin", f"+refs/heads/{branch}:refs/remotes/origin/{branch}"],
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            process.wait(timeout=max(0.0, until - time.monotonic()))
        finally:
            finish_group(process)
