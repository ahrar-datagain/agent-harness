"""Where a thread or helper starts. Only an explicit auto can move work without a worktree."""

import os
import subprocess
import time
from collections import Counter
from collections.abc import Collection, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Final, NamedTuple, cast

from harness_core import (
    host,
    machines,
    migration_view,
    neighbours,
    neighbours_list,
    neighbours_place,
    paths,
    places_files,
    places_trip,
    screen,
    shared,
    threads,
)
from harness_core.catalog import Catalog
from harness_core.errors import HarnessError
from harness_core.late import day
from harness_core.neighbours_list import World
from harness_core.places_files import Stays
from harness_core.processes import finish_group

type Row = dict[str, Any]

LAUNCH: Final = "t3_thread_launch"
DELEGATE: Final = "delegate_task"
MATCHER: Final = f"^mcp__t3-code__({LAUNCH}|{DELEGATE})$"
PER_AGENT: Final = 0.35
"""The processors that a running agent uses for its own commands: 22 agents used seven on 25 December 2026."""
NEAR: Final = 0.1
"""If another machine has only so little less to do than this one, the way there isn't worth it."""
BUSY: Final = 1.0
"""From here on every processor has something to do, and the machine has no more room."""
FULL: Final = 97
TIGHT: Final = 90
"""From so many percent of a limit an account counts as used up, or as nearly so."""
FRESH_S: Final = 60
"""By then a thread that was put somewhere is in the list as one that runs there."""
_RUNS: Final = ("running", "starting", "preparing")
KEPT: Final = 300
KEPT_S: Final = 7 * 86_400
AGAIN_S: Final = 3_600
HINT: Final = 600
FETCH_S: Final = 4.0
_FETCH_END: Final = ContextVar("fetch_end", default=float("inf"))
_BOUND: Final = (
    "scratch",
    "attachments",
    "workflowRun",
    "outputSchema",
    "reviewPullRequest",
)
"""With one of these the thread hangs on this machine, or nobody has looked yet whether it does."""


class _Order(NamedTuple):
    """What stays the same if the preferred machine cannot take this call."""

    call: Row
    strategy: Row
    route: str
    worktree: bool
    parent: Row | None
    here: str
    now: float
    end: float


def decide(
    config: paths.HarnessPaths,
    payload: Row,
    thread: str,
    now: float,
    deadline: float = float("inf"),
) -> Row | None:
    """The changed call and an explanation, or None to leave it alone."""
    # The listener allows 14 seconds, including the final one-second placement write.
    end = min(deadline, time.monotonic() + 14) - 1
    given: object = payload.get("tool_input")
    tool = str(payload.get("tool_name", "")).removeprefix("mcp__t3-code__")
    if tool not in (LAUNCH, DELEGATE) or not isinstance(given, dict):
        return None
    call = cast(Row, given)
    asked = str(call.get("clientRequestId") or "")
    helper = tool == DELEGATE
    plan: object = call.get("target" if helper else "workspaceStrategy", {})
    strategy = cast(Row, plan) if isinstance(plan, dict) else {}
    destination = strategy if helper else call
    route = destination.get("environmentId", "")
    auto = route == machines.AUTO
    named = bool(route) and not auto
    worktree = (call.get("isolation") if helper else strategy.get("type")) == "worktree"
    if not route and ("environmentId" in destination or not worktree):
        return None
    if not auto and call.get("delegatedFrom"):
        return None
    request: Row = {"thread": thread, "tool": tool, "asked": asked, "auto": auto}
    if not isinstance(plan, dict) or any(call.get(key) for key in _BOUND):
        reason = "the call needs this machine"
    elif helper and (
        "environmentId" in call
        or not isinstance(call.get("task"), str)
        or not call["task"].strip()
        or call.get("isolation", "shared") not in ("shared", "worktree")
    ):
        reason = "the helper needs a task and a valid target"
    elif not helper and (
        strategy.get("type", "root") not in ("root", "worktree")
        or strategy.get("repositories")
    ):
        reason = "the call names a specific checkout or repository selection"
    else:
        reason = ""
    if reason and not auto:
        return None
    row: Row
    try:
        with neighbours.opened(config.state) as db:
            if not db:
                raise Stays("there is no list of machines yet")
            kept = migration_view.kept(db, "here", "placed")
            placed: list[Row] = kept.get("placed", [])
            if not named and (one := _previous(placed, request)):
                return _answer(call, one, auto)
            here: str = kept.get("here", {}).get("id", "")
            if not here:
                raise Stays("the caller's machine is not known yet")
            if route == here:
                return None
            all_, _ = neighbours_list.world(db, here)
            if auto and (project := destination.get("projectId")):
                # T3 also needs the local id if every candidate declines or this is a retry.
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
                raise Stays("the parent's checkout is not known yet")
            if parent and (cwd := payload.get("cwd")):
                if (
                    not Path(cwd)
                    .resolve()
                    .is_relative_to(Path(parent["folder"]).resolve())
                ):
                    raise Stays("the parent has changed its checkout")
            lines = db.execute("SELECT id, name, problem FROM lines").fetchall()
            ways = {id_: name for id_, name, problem in lines if id_ and not problem}
            missing = [name for id_, name, _ in lines if id_ not in all_.machines]
        if time.monotonic() >= end:
            raise Stays("no time left to check another machine")
        order = _Order(call, strategy, route, worktree, parent, here, now, end)
        row = _place(config, order, thread, all_, ways, placed, missing, request)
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
        row = {
            "to": "",
            "why": exc.code
            if isinstance(exc, HarnessError)
            else f"could not check placement ({type(exc).__name__})",
        }
    if named:
        if waits := row.get("waits"):
            return _context(waits)
        if (hint := row.get("hint")) and time.monotonic() < deadline:
            with (
                suppress(*neighbours.broken()),
                neighbours.writing(config.state, 1) as db,
            ):
                if _first(db, "auto_hint", thread, now):
                    return _context(hint)
        return None
    empty: Row = {"at": now, **request, "change": {}, "line": ""}
    row = empty | row
    try:
        row = _note(config, row, now, deadline)
    except neighbours.broken():
        if auto and asked:
            row.update(change={}, why="the decision could not be saved for a retry")
    return _answer(call, row, auto)


def _context(line: str, **more: object) -> Row:
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "additionalContext": screen.line(line, HINT),
            **more,
        }
    }


def _answer(call: Row, row: Row, auto: bool) -> Row | None:
    warning = row.get("warning", "")
    if row["change"]:
        line = f"{warning} {row['line']}".strip()
        return _context(line, updatedInput=call | row["change"])
    if auto or row.get("copy"):
        # Remove only the routing word. A local retry keeps every option the caller supplied.
        local = call.copy()
        if row["tool"] == DELEGATE:
            target = dict(local.pop("target"))
            del target["environmentId"]
            if "local" in row:
                target["projectId"] = row["local"]
            if target:
                local["target"] = target
        else:
            local.pop("environmentId", None)
            if base := row.get("copy"):
                local["workspaceStrategy"] = {
                    **local["workspaceStrategy"],
                    "baseRef": base,
                    "startFromOrigin": False,
                }
            if "local" in row:
                local["projectId"] = row["local"]
        line = f"This stays here because {row['why'] or 'the previous decision has expired'}."
        if row.get("different"):
            line += " Use t3_thread_launch with a worktree to take the starting commit along."
        return _context(f"{warning} {line}".strip(), updatedInput=local)
    if row.get("tip"):
        return _context(
            "This helper stays here because T3 would start it elsewhere from another commit. "
            "For independent work, use t3_thread_launch with a worktree. Its commit travels along."
        )
    return None


def _previous(placed: Collection[Row], request: Row) -> Row | None:
    """A retry on another machine would start a second task. Older entries are all launches."""
    if request["asked"]:
        for one in placed:
            if one.get("tool", LAUNCH) == request["tool"] and (
                one["thread"],
                one["asked"],
            ) == (request["thread"], request["asked"]):
                return one
    return None


def _first(db: Any, key: str, thread: str, now: float) -> bool:
    """Check and claim the hourly advice in the same short write transaction."""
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
        # A concurrent retry may have decided while we were away. Only one decision counts.
        if previous := _previous(was, row):
            return previous
        # A late answer was discarded. A retry must stay here too.
        late = time.monotonic() >= deadline
        if late:
            row.update(to="", change={}, line="", why="the call already went ahead")
        # An auto retry must not switch to local while its request id is still known.
        young: list[Row] = []
        for one in was:
            if now - one["at"] < KEPT_S:
                again = one["asked"] and (one.get("auto") or now - one["at"] < AGAIN_S)
                young.append(one if again else {**one, "change": {}})
        neighbours_list.keep(db, now, placed=[*young, row][-KEPT:])
        if (
            row.get("different")
            and not row.get("auto")
            and not late
            and _first(db, "advised", row["thread"], now)
        ):
            return row | {"tip": True}
        return row


# --- which machine ----------------------------------------------------------------------------------------------------


def _limits(said: Row, instance: str, model: str, now: float) -> Iterator[tuple[float, float]]:  # fmt: skip
    """How much of its account is used there, and until when, for each limit that holds for this model."""
    for id_, (used, until) in said["used"].get(instance, {}).items():
        # Some limits hold for one family of models alone, and say so at the beginning or the end.
        first, last = id_.split("-")[0], id_.rpartition("_")[2]
        other = (
            first == "3p"
            and model.startswith("gemini")
            or first == "gemini"
            and not model.startswith("gemini")
        )
        other |= id_.startswith("seven_day_") and last not in model
        if not other and (not until or until > now):
            yield used, until


def _used(said: Row, instance: str, model: str, now: float) -> float:
    """By the limit that is nearest."""
    return max((used for used, _ in _limits(said, instance, model, now)), default=0.0)


def full(said: Row, model: Row, now: float) -> bool:
    """Whether the account with which this model works is used up there. T3 begins nothing then, and says nothing about it."""
    instance, name = str(model.get("instanceId", "")), str(model.get("model", ""))
    return bool(said.get("used")) and _used(said, instance, name, now) >= FULL


def loads(
    all_: World, placed: Collection[Row], now: float
) -> tuple[dict[str, float], Counter[str]]:
    """What each machine has to do, as a share of its processors, and how many agents run there. Whoever was put there just
    now counts, or ten that are opened in a minute would all go to the same one."""
    runs = Counter(who[0] for who, row in all_.people.items() if row["state"] in _RUNS)
    runs.update(one["to"] for one in placed if one["to"] and now - one["at"] < FRESH_S)
    return {
        id_: said["busy"] / 100 + PER_AGENT * runs[id_] / said["cores"]
        for id_, said in all_.offers.items()
        if said and said["cores"]
    }, runs


def _helper_model(target: Row, parent: Row) -> Row:
    """T3 inherits the instance and model separately. A different instance needs a model of its own."""
    own = parent.get("instanceId")
    instance = target.get("providerInstanceId")
    if driver := target.get("driverKind"):
        kinds = Catalog().instances
        matches = [key for key, kind in kinds.items() if kind == driver]
        if not instance:
            instance = (
                own if own in matches else matches[0] if len(matches) == 1 else None
            )
        if instance not in matches:
            raise Stays("it is unclear which provider should run the helper")
    instance = instance or own
    name = target.get("model") or (parent.get("model") if instance == own else None)
    if not instance or not name:
        raise Stays("the helper has no known provider and model")
    return {"instanceId": instance, "model": name}


def _local_project(all_: World, here: str, requested: str) -> str:
    """An id copied from a previous launch can belong to any peer, including a busy one."""
    mine = all_.offers[here]
    if any(one["id"] == requested for one in mine["projects"]):
        return requested
    matches = {
        tuple(sorted(one["repos"]))
        for offer in all_.offers.values()
        for one in offer.get("projects", ())
        if one["id"] == requested
    }
    if len(matches) == 1:
        local, why = neighbours_place.match(mine, matches.pop())
        if local:
            return str(local["id"])
        raise Stays(why.replace("there", "here"))
    raise Stays("the named project cannot be matched here")


def _place(
    config: paths.HarnessPaths,
    order: _Order,
    thread: str,
    all_: World,
    ways: Mapping[str, str],
    placed: Collection[Row],
    missing: list[str],
    request: Row,
) -> Row:
    call, strategy, route, worktree, parent, here, now, end = order
    rules = places_files.rules(config)
    own, model = threads.about(thread)
    model = (
        _helper_model(strategy, model)
        if parent
        else cast(Row, call.get("modelSelection") or model)
    )
    instance, name = str(model.get("instanceId", "")), str(model.get("model", ""))
    wanted = str((strategy if parent else call).get("projectId") or own)
    auto = route == machines.AUTO
    named = bool(route) and not auto
    if named and (offer := all_.offers.get(route)):
        limits = _limits(offer, instance, name, now)
        if out := [until for used, until in limits if used >= FULL]:
            until = f" until {day(max(out))}" if all(out) else ""
            return {
                "waits": f"{all_.machines[route][0]} has no room left on its account of {instance}{until}. T3 begins nothing there before, and says "
                'nothing about it. Stop this one, and give it environmentId "auto" or a machine that has room.'
            }
    if named and wanted != own:
        # Explicit destinations use the project id over there, not the local id.
        remote = next(
            (p for p in all_.offers[route]["projects"] if p["id"] == wanted), None
        )
        local = (
            neighbours_place.project_of(all_.offers[here], remote["repos"])
            if remote
            else None
        )
        if not local:
            return {}
        wanted = local["id"]
    if parent and wanted != own and not (auto and not worktree):
        raise Stays("the helper names a different project")
    mine = next(
        (one for one in all_.offers[here]["projects"] if one["id"] == wanted), None
    )
    projects = dict(threads.for_work()[0])
    folder = projects.get(wanted)
    if not mine or not mine["repos"] or not folder:
        raise Stays("nobody knows here which project it is for")
    if not instance:
        raise Stays("nobody knows here with which model it works")
    ids = {*mine["repos"]}
    load, runs = loads(all_, placed, now)
    repos = places_trip.repositories(config, Path(folder))
    if parent and (repos.keys() != ids or len(ids) != len(mine["repos"])):
        raise Stays("the repositories of the parent are unclear")
    if worktree and not parent and not named:
        # A local fallback or a retry needs the same base and warning as a trip to another machine.
        request.update(
            neighbours_place.cached_start(config, repos.values(), strategy, now)
        )
    choices: dict[str, Row] = {}

    def worth(id_: str) -> float:
        tight = _used(all_.offers[id_], instance, name, now) >= TIGHT
        return load[id_] + 0.5 * tight

    def not_there(id_: str) -> str:
        """Why it can't be this machine. Empty if it can."""
        said = all_.offers[id_]
        if id_ not in ways:
            return "it is not reached from here"
        allowed = {
            k for k, repo in repos.items() if machines.may_have(config, ways[id_], repo)
        }
        wanted = allowed if parent else ids
        if why := neighbours_place.why_not(all_, id_, here, wanted, now):
            return why
        if not said["takes"]:
            return "it takes no agents of others"
        if instance not in said["providers"]:
            return f"{instance} is not signed in"
        if _used(said, instance, name, now) >= FULL:
            return f"its account of {instance} is used up"
        project = neighbours_place.project_of(said, wanted)
        assert project
        its = project["repos"]
        if parent and worktree and sorted(its) != sorted(allowed):
            if absent := allowed - set(its):
                return f"{', '.join(repos[k].name for k in sorted(absent))} not there"
            return "it has a different set of repositories"
        if ids.intersection(its) - allowed:
            return "by the settings here it gets nothing of this project"
        choices[id_] = project
        return ""

    nots = {
        id_: not_there(id_) if id_ in load else "no recent offer of room"
        for id_ in all_.machines
        if id_ != here
    }
    able = [id_ for id_, why in nots.items() if not why]
    full = (
        instance not in all_.offers[here]["providers"]
        or _used(all_.offers[here], instance, name, now) >= FULL
    )
    light = (
        bool(route) and host.settings(config).get("listener", {}).get("light") is True
    )
    local_ok = not light and not full and here in load
    late = {id_ for id_ in able if all_.offers[id_]["last"]}
    candidates = set(able)
    if local_ok:
        candidates.add(here)
    if not any(worth(id_) < BUSY for id_ in candidates - late):
        late.clear()

    def rank(id_: str) -> tuple[bool, float, float, float]:
        score = worth(id_)
        return (
            id_ in late,
            round(score, 1),
            -all_.offers[id_]["memory"],
            score if auto else 0.0,
        )

    if named:
        # A pin is advice-only. Do not read the brief, connect to a peer or reserve room.
        alternatives = candidates - late - {route}
        if (
            not alternatives
            or route not in load
            or now - all_.machines[route][2] > neighbours_place.FRESH_S
        ):
            return {}
        better = min(alternatives, key=rank)
        if load[better] > load[route] - NEAR:
            return {}

        def describe(id_: str) -> str:
            return f"{all_.machines[id_][0]} has {_count(all_, runs, id_)} ({load[id_]:.0%} load)"

        return {
            "hint": f'{describe(route)} and {describe(better)}, so try environmentId "auto" next time.'
        }

    # Filter before doing any preparation. A local choice never needs a transfer.
    ready: list[str] = []
    for best in sorted(able, key=rank):
        if best in late and local_ok and worth(here) < BUSY:
            nots[best] = "it is the last choice, and there is room here"
        elif local_ok and worth(best) > worth(here) - NEAR:
            nots[best] = "no more room than here"
        else:
            ready.append(best)

    def stays(different: bool = False) -> Row:
        reasons = [f"{all_.machines[k][0]}: {why}" for k, why in nots.items()]
        reasons.extend(f"{name}: unreachable" for name in missing)
        why = "no other machine can take it" + (
            f" ({'; '.join(reasons)})" if reasons else ""
        )
        return {"to": here if auto else "", "why": why, "different": different}

    if not ready:
        return stays()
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
    starts: dict[str, str] = {}
    if worktree and not parent:
        needed = {k for peer in ready for k in choices[peer]["repos"]}
        starts = _starts(
            {k: repo for k, repo in repos.items() if k in needed}, strategy, end
        )

    different = False
    for best in ready:
        if time.monotonic() >= end:
            nots[best] = "no time left to check it"
            continue
        try:
            change, parcel = _send(
                config,
                order,
                ways[best],
                best,
                choices[best],
                Path(folder),
                repos,
                model,
                prepared,
                starts,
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
            omitted = parcel.omissions()
            line = screen.line(line, HINT - len(omitted)) + omitted
            return {"to": best, "why": "", "change": change, "line": line}
        except places_trip.Different as no:
            different = True
            if not auto:
                return {
                    "to": "",
                    "why": str(no),
                    "different": here in load and worth(best) < worth(here),
                }
            nots[best] = "T3 would start the helper from a different commit"
        except (Stays, shared.No, HarnessError, OSError) as exc:
            if not auto:
                raise
            why = (
                str(exc)
                if isinstance(exc, (Stays, shared.No))
                else "could not check the project"
            )
            nots[best] = why.removeprefix(f"{ways[best]} says: ").removeprefix(
                f"{ways[best]}: "
            )
    return stays(different)


def _send(
    config: paths.HarnessPaths,
    order: _Order,
    name: str,
    best: str,
    project: Row,
    folder: Path,
    repos: Mapping[str, Path],
    model: Row,
    prepared: places_files.Parcel,
    starts: Mapping[str, str],
) -> tuple[Row, places_files.Parcel]:
    call, strategy, _, worktree, parent, here, now, end = order
    its = set(project["repos"])
    parcel = prepared.for_peer(repo for k, repo in repos.items() if k not in its)
    repos = {k: repo for k, repo in repos.items() if k in its}
    field = "task" if parent else "message"
    text = str(call.get(field) or "")
    checkout = Path(parent["folder"]) if parent else None
    asked: Row = {"project": project["id"], "key": places_trip.key(now)}
    if not worktree:
        asked.update(v=places_trip.ROOT, start={}, branch="", repos=list(repos))
    elif parent and checkout:
        asked |= places_trip.for_helper(folder, repos, checkout, parent["branch"])
        asked.update(caller=here, root=str(folder.resolve()))
    else:
        asked["branch"] = str(strategy.get("branch") or "")
        asked["start"] = {k: starts[k] for k in repos}
    way = machines.reach(machines.load(config)[name])
    left = min(places_trip.TRIP_S, end - time.monotonic())
    if left <= 0:
        raise Stays("there was no time left to check the project")
    came = places_trip.go(config, name, way, asked, repos, parcel, left)
    if time.monotonic() >= end:
        raise Stays("there was no time left to confirm the transfer")
    destination = {"environmentId": best, "projectId": project["id"]}
    change: Row
    if parent:
        # T3 owns the task, its Lineage entry and its completion on the parent. Keep the original tool.
        change = {"target": strategy | destination}
    else:
        begin = (
            {"baseRef": came["base"], "startFromOrigin": False}
            if worktree
            else {"type": "root"}
        )
        change = {
            **destination,
            "modelSelection": model,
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
        where = (
            ""
            if worktree
            else " It works in the project's main folder there, outside your checkout."
        )
        return (
            f"The helper goes to {name} ({counts})"
            f"{' with the files your task names' * files_}.{where} T3 returns its answer here. Keep its taskId for status or cancellation."
        )
    start = (
        f"from the same commit as here ({ref or 'the main line'})"
        if worktree
        else "in the project's main folder"
    )
    return (
        f"The thread goes to {name} ({counts})."
        f" It starts {start}"
        f"{' with the named files' * files_}. Use environmentId {to} for follow-ups."
    )


# --- what it begins from ----------------------------------------------------------------------------------------------


def _starts(repos: Mapping[str, Path], strategy: Row, end: float) -> dict[str, str]:
    """Resolve each repository once. Even queued fetches share the same four seconds."""
    until = min(end, time.monotonic() + FETCH_S)
    ref = str(strategy.get("baseRef") or "")
    origin = strategy.get("startFromOrigin") is not False

    def start(repo: Path) -> str:
        with _FETCH_END.set(until):
            return _commit(repo, ref, origin)

    with ThreadPoolExecutor() as pool:
        return dict(zip(repos, pool.map(start, repos.values()), strict=True))


def _commit(repo: Path, ref: str, origin: bool) -> str:
    """The commit that T3 would begin from here. With `origin` it is the newest one of the server, if that has this branch."""
    branch = ref.removeprefix("refs/heads/").removeprefix("origin/")
    tried = [ref] if ref else []
    if origin:
        far = f"refs/remotes/origin/{branch}" if branch else "refs/remotes/origin/HEAD"
        if branch:
            tip, cached = neighbours_place.origin_tip(repo, branch)
            if cached:
                # Even an old copy must work offline. cached_start puts its age in the answer.
                return tip
            if tip:
                _fetch(repo, branch)
        tried = [far, *tried]
    # T3 begins in a repository without this branch from what is checked out there.
    for one in (*tried, "HEAD"):
        if said := places_trip.resolve_ref(repo, one):
            return said
    raise Stays(f"{repo.name} has no commit yet")


def _fetch(repo: Path, branch: str) -> None:
    """The newest of the server, as T3 asks for it as well. If it doesn't answer, what was known last counts."""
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
