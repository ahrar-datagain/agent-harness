"""Where a new thread or helper starts. A named machine, a shared checkout or any doubt leaves the call as written."""

import os
import subprocess
import time
from collections import Counter
from collections.abc import Collection, Mapping
from contextlib import suppress
from pathlib import Path
from typing import Any, Final, cast

from harness_core import (
    machines,
    migration_view,
    neighbours,
    neighbours_list,
    neighbours_place,
    paths,
    places_files,
    places_trip,
    shared,
    threads,
)
from harness_core.catalog import Catalog
from harness_core.errors import HarnessError
from harness_core.neighbours_list import World
from harness_core.places_files import Stays

type Row = dict[str, Any]

LAUNCH: Final = "t3_thread_launch"
DELEGATE: Final = "delegate_task"
SEND: Final = "t3_thread_send"
"""Never moved. It is asked for the lessons that a new piece of work lacks (`memory.moments`)."""
MATCHER: Final = f"^mcp__t3-code__({LAUNCH}|{DELEGATE}|{SEND})$"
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
_BOUND: Final = (
    "scratch",
    "attachments",
    "workflowRun",
    "delegatedFrom",
    "outputSchema",
    "reviewPullRequest",
)
"""With one of these the thread hangs on this machine, or nobody has looked yet whether it does."""


def decide(
    config: paths.HarnessPaths,
    payload: Row,
    thread: str,
    now: float,
    deadline: float = float("inf"),
) -> Row | None:
    """The changed call and an explanation, or None to leave it alone."""
    given: object = payload.get("tool_input")
    tool = str(payload.get("tool_name", "")).removeprefix("mcp__t3-code__")
    if tool not in (LAUNCH, DELEGATE) or not isinstance(given, dict):
        return None
    call = cast(Row, given)
    asked = str(call.get("clientRequestId") or "")
    if "environmentId" in call or any(call.get(key) for key in _BOUND):
        return None
    helper = tool == DELEGATE
    plan: object = call.get("target", {}) if helper else call.get("workspaceStrategy")
    if not isinstance(plan, dict):
        return None
    strategy = cast(Row, plan)
    if helper:
        if call.get("isolation") != "worktree" or "environmentId" in strategy:
            return None
        if not isinstance(call.get("task"), str) or not call["task"].strip():
            return None
    elif strategy.get("type") != "worktree" or strategy.get("repositories"):
        return None
    request: Row = {"thread": thread, "tool": tool, "asked": asked}
    row: Row
    try:
        with neighbours.opened(config.state) as db:
            if not db:
                return None
            kept = migration_view.kept(db, "here", "placed")
            placed: list[Row] = kept.get("placed", [])
            if one := _previous(placed, request):
                return _answer(call, one)
            here: str = kept["here"]["id"]
            all_, _ = neighbours_list.world(db, here)
            parent = all_.people[here, thread] if helper else None
            if (
                parent
                and (cwd := payload.get("cwd"))
                and not Path(cwd).resolve().is_relative_to(parent["folder"])
            ):
                raise Stays("the parent has changed its checkout")
            lines = "SELECT id, name FROM lines WHERE id <> '' AND problem = ''"
            ways: dict[str, str] = dict(db.execute(lines))
        if time.monotonic() >= deadline:
            raise Stays("the call already went ahead")
        row = _place(
            config, call, strategy, thread, here, all_, ways, placed, now, parent
        )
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
            else threads.one_line(repr(exc)),
        }
    empty: Row = {"at": now, **request, "change": {}, "line": ""}
    row = empty | row
    with suppress(*neighbours.broken(), HarnessError, OSError):
        row = _note(config, row, now, deadline)
    return _answer(call, row)


def _answer(call: Row, row: Row) -> Row | None:
    if row.get("tip"):
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "additionalContext": (
                    "This helper stays here because T3 would start it elsewhere from another commit. "
                    "For independent work, use t3_thread_launch with a worktree. Its commit travels along."
                ),
            }
        }
    if not row["change"]:
        return None
    said = {
        "hookEventName": "PreToolUse",
        "updatedInput": call | row["change"],
        "additionalContext": row["line"],
    }
    return {"hookSpecificOutput": said}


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


def _note(config: paths.HarnessPaths, row: Row, now: float, deadline: float) -> Row:
    with neighbours.writing(config.state, 1) as db:
        kept = migration_view.kept(db, "placed", "advised")
        was: list[Row] = kept.get("placed", [])
        # A concurrent retry may have decided while we were away. Only one decision counts.
        if previous := _previous(was, row):
            return previous
        # A late answer was discarded. A retry must stay here too.
        late = time.monotonic() >= deadline
        if late:
            row.update(to="", change={}, line="", why="the call already went ahead")
        # Only a call that can come once more needs its change again, and that comes soon.
        young: list[Row] = []
        for one in was:
            if now - one["at"] < KEPT_S:
                again = one["asked"] and now - one["at"] < AGAIN_S
                young.append(one if again else {**one, "change": {}})
        neighbours_list.keep(db, now, placed=[*young, row][-KEPT:])
        if row.get("different") and not late:
            told = {
                k: v for k, v in kept.get("advised", {}).items() if now - v < AGAIN_S
            }
            if row["thread"] not in told:
                neighbours_list.keep(db, now, advised={**told, row["thread"]: now})
                return row | {"tip": True}
        return row


# --- which machine ----------------------------------------------------------------------------------------------------


def _used(said: Row, instance: str, model: str, now: float) -> float:
    """How much of its account is used there, by the limit that is nearest for this model."""
    most = 0.0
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
            most = max(most, used)
    return most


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


def _place(
    config: paths.HarnessPaths,
    call: Row,
    strategy: Row,
    thread: str,
    here: str,
    all_: World,
    ways: Mapping[str, str],
    placed: Collection[Row],
    now: float,
    parent: Row | None,
) -> Row:
    rules = places_files.rules(config)
    own, model = threads.about(thread)
    wanted = str((strategy if parent else call).get("projectId") or own)
    if parent and wanted != own:
        raise Stays("the helper names a different project")
    mine = next(
        (one for one in all_.offers[here]["projects"] if one["id"] == wanted), None
    )
    folder = dict(threads.for_work()[0]).get(wanted)
    if not mine or not mine["repos"] or not folder:
        raise Stays("nobody knows here which project it is for")
    model = (
        _helper_model(strategy, model)
        if parent
        else cast(Row, call.get("modelSelection") or model)
    )
    instance, name = str(model.get("instanceId", "")), str(model.get("model", ""))
    if not instance:
        raise Stays("nobody knows here with which model it works")
    ids = {*mine["repos"]}
    load, runs = loads(all_, placed, now)
    repos = places_trip.repositories(config, Path(folder))
    if parent and (repos.keys() != ids or len(ids) != len(mine["repos"])):
        raise Stays("the repositories of the parent are unclear")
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
        if parent and sorted(its) != sorted(allowed):
            return "it has a different set of repositories"
        if ids.intersection(its) - allowed:
            return "by the settings here it gets nothing of this project"
        choices[id_] = project
        return ""

    nots = {
        id_: not_there(id_) if id_ in load else "it has an older harness"
        for id_ in all_.offers
        if id_ != here
    }
    able = [id_ for id_, why in nots.items() if not why]
    full = (
        instance not in all_.offers[here]["providers"]
        or _used(all_.offers[here], instance, name, now) >= FULL
    )
    late = {id_ for id_ in able if all_.offers[id_]["last"]}
    others = {*able, *({here} & load.keys() if not full else ())} - late
    if any(worth(id_) < BUSY for id_ in others):
        nots |= dict.fromkeys(
            late, "it is the last choice, and there is room elsewhere"
        )
        able = [id_ for id_ in able if id_ not in late]
    # Of two that are as good as each other the one with more memory.
    best = min(
        able,
        key=lambda id_: (round(worth(id_), 1), -all_.offers[id_]["memory"]),
        default="",
    )
    if not best or not full and here in load and worth(best) > worth(here) - NEAR:
        said = [
            f"{all_.machines[id_][0]}: {why or 'no more room than here'}"
            for id_, why in nots.items()
        ]
        raise Stays(f"no other machine has more room for it ({'; '.join(said)})")
    project = choices[best]
    omitted = {repo: () for k, repo in repos.items() if k not in project["repos"]}
    repos = {k: repo for k, repo in repos.items() if repo not in omitted}
    field = "task" if parent else "message"
    text = str(call.get(field) or "")
    checkout = Path(parent["folder"]) if parent else None
    parcel = places_files.named(
        text,
        Path(folder),
        repos.values(),
        Path.home(),
        {**rules.shut, **omitted},
        checkout=checkout,
    )
    asked: Row = {"project": project["id"], "key": places_trip.key(now)}
    ref = str(strategy.get("baseRef") or "")
    if parent and checkout:
        asked |= places_trip.for_helper(Path(folder), repos, checkout, parent["branch"])
        asked.update(caller=here, root=str(Path(folder).resolve()))
    else:
        origin = strategy.get("startFromOrigin")
        asked["branch"] = str(strategy.get("branch") or "")
        asked["start"] = {
            id_: _commit(repo, ref, origin is not False) for id_, repo in repos.items()
        }
    way = machines.reach(machines.load(config)[ways[best]])
    try:
        came = places_trip.go(
            config, ways[best], way, asked, repos, parcel, places_trip.TRIP_S
        )
    except places_trip.Different as no:
        return {
            "to": "",
            "why": str(no),
            "different": bool(parent and here in load and worth(best) < worth(here)),
        }
    destination = {"environmentId": best, "projectId": project["id"]}
    change: Row
    if parent:
        # T3 owns the task, its Lineage entry and its completion on the parent. Keep the original tool.
        change = {"target": strategy | destination}
    else:
        begin = {"baseRef": came["base"], "startFromOrigin": False}
        change = {
            **destination,
            "modelSelection": model,
            "workspaceStrategy": strategy | begin,
        }
    if text:
        change[field] = places_files.there(text, parcel, str(came["home"]))
    line = _line(
        all_,
        here,
        best,
        runs,
        ref,
        bool(parcel.files or parcel.own),
        helper=bool(parent),
    )
    return {"to": best, "why": "", "change": change, "line": line}


def _line(
    all_: World,
    here: str,
    to: str,
    runs: Counter[str],
    ref: str,
    files_: bool,
    *,
    helper: bool,
) -> str:
    def said(id_: str) -> str:
        many = f"{runs[id_]} agent{'s' * (runs[id_] != 1)}"
        return f"{many} on {all_.offers[id_]['cores']} cores"

    name = all_.machines[to][0]
    if helper:
        return (
            f"The helper goes to {name} ({said(to)} there, {said(here)} here)"
            f"{' with the files your task names' * files_}. T3 returns its answer here. Keep its taskId for status or cancellation."
        )
    return (
        f"The harness has put this thread on {name}, because it has more room: {said(to)} there, {said(here)} here."
        f" It starts from the same commit as here ({ref or 'the main line'})"
        f"{', and the files that your message names went along' * files_}. For every further call about it add"
        f' environmentId "{to}". If it has to be on another machine, name that `environmentId` in the call that opens it.'
    )


# --- what it begins from ----------------------------------------------------------------------------------------------


def _commit(repo: Path, ref: str, origin: bool) -> str:
    """The commit that T3 would begin from here. With `origin` it is the newest one of the server, if that has this branch."""
    branch = ref.removeprefix("refs/heads/").removeprefix("origin/")
    tried = [ref] if ref else []
    if origin:
        far = f"refs/remotes/origin/{branch}" if branch else "refs/remotes/origin/HEAD"
        if branch and places_trip.resolve_ref(repo, far):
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
    with suppress(OSError, subprocess.SubprocessError):
        subprocess.run(
            [*ask, "origin", f"+refs/heads/{branch}:refs/remotes/origin/{branch}"],
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=4,
        )
