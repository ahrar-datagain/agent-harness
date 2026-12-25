"""Where a new thread of an agent starts: the harness puts it on the machine that is best for it, and says so in one line.

T3 shares out only what a person opens in the app. What an agent opens began on the machine of that agent, and so almost
half of all threads were on one machine. The answer comes as a change of the call before it goes out.

Whoever names a machine means it. A thread without a checkout of its own is to work in this very folder, so it stays as well.
And whenever something is missing, unclear or too slow, the call goes out as the agent has written it."""

import json
import os
import subprocess
import sys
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
    own_changes,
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
EVENTS: Final = ("PreToolUse",)
MATCHER: Final = f"^mcp__t3-code__{LAUNCH}$"
LIMIT_S: Final = 15
"""How long the call may be held up. Mostly it takes about two seconds, and T3 needs longer than that to begin a thread."""
TRIP_S: Final = 11.0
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
    config: paths.HarnessPaths, payload: Row, thread: str, now: float
) -> Row | None:
    """The changed call and the line for the agent, in the form that a hook gives back. None: it goes out as it is."""
    given: object = payload.get("tool_input")
    if not str(payload.get("tool_name", "")).endswith(LAUNCH) or not isinstance(
        given, dict
    ):
        return None
    call = cast(Row, given)
    asked = str(call.get("clientRequestId") or "")
    plan: object = call.get("workspaceStrategy")
    if call.get("environmentId") or any(call.get(key) for key in _BOUND):
        return None
    strategy = cast(Row, plan) if isinstance(plan, dict) else {}
    if strategy.get("type") != "worktree" or strategy.get("repositories"):
        return None
    row: Row
    try:
        with neighbours.opened(config.state) as db:
            if not db:
                return None
            kept = migration_view.kept(db, "here", "placed")
            here: str = kept["here"]["id"]
            all_, _ = neighbours_list.world(db, here)
            lines = "SELECT id, name FROM lines WHERE id <> '' AND problem = ''"
            ways: dict[str, str] = dict(db.execute(lines))
        placed: list[Row] = kept.get("placed", [])
        for one in placed:
            # The same call once more. On another machine it would begin a second thread.
            if asked and (one["thread"], one["asked"]) == (thread, asked):
                again = call | one["change"]
                return _answer(again, one["line"]) if one["change"] else None
        row = _place(config, call, strategy, thread, here, all_, ways, placed, now)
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
    empty: Row = {"at": now, "thread": thread, "asked": asked, "change": {}, "line": ""}
    row = empty | row
    with suppress(*neighbours.broken(), HarnessError, OSError):
        _note(config, row, now)
    return _answer(call | row["change"], row["line"]) if row["to"] else None


def _answer(call: Row, line: str) -> Row:
    said = {"hookEventName": EVENTS[0], "updatedInput": call, "additionalContext": line}
    return {"hookSpecificOutput": said}


def _note(config: paths.HarnessPaths, row: Row, now: float) -> None:
    with neighbours.writing(config.state, 1) as db:
        was: list[Row] = migration_view.kept(db, "placed").get("placed", [])
        # Only a call that can come once more needs its change again, and that comes soon.
        young: list[Row] = []
        for one in was:
            if now - one["at"] < KEPT_S:
                again = one["asked"] and now - one["at"] < AGAIN_S
                young.append(one if again else {**one, "change": {}})
        neighbours_list.keep(db, now, placed=[*young, row][-KEPT:])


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
) -> Row:
    rules = places_files.rules(config)
    own, model = threads.about(thread)
    wanted = str(call.get("projectId") or own)
    mine = next(
        (one for one in all_.offers[here]["projects"] if one["id"] == wanted), None
    )
    folder = dict(threads.for_work()[0]).get(wanted)
    if not mine or not mine["repos"] or not folder:
        raise Stays("nobody knows here which project it is for")
    model = cast(Row, call.get("modelSelection") or model)
    instance, name = str(model.get("instanceId", "")), str(model.get("model", ""))
    if not instance:
        raise Stays("nobody knows here with which model it works")
    ids = {*mine["repos"]}
    load, runs = loads(all_, placed, now)
    repos = places_trip.repositories(config, Path(folder))

    def worth(id_: str) -> float:
        tight = _used(all_.offers[id_], instance, name, now) >= TIGHT
        return load[id_] + 0.5 * tight

    def not_there(id_: str) -> str:
        """Why it can't be this machine. Empty if it can."""
        said = all_.offers[id_]
        if why := neighbours_place.why_not(all_, id_, here, ids, now):
            return why
        if not said["takes"]:
            return "it takes no agents of others"
        if instance not in said["providers"]:
            return f"{instance} is not signed in"
        if _used(said, instance, name, now) >= FULL:
            return f"its account of {instance} is used up"
        if id_ not in ways:
            return "it is not reached from here"
        project = neighbours_place.project_of(said, ids)
        its = project["repos"] if project else ()
        goes = [repo for one, repo in repos.items() if one in its]
        if not all(machines.may_have(config, ways[id_], repo) for repo in goes):
            return "by the settings here it gets nothing of this project"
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
    project = neighbours_place.project_of(all_.offers[best], ids)
    assert project, "a machine without it is not among them"
    text = str(call.get("message") or "")
    parcel = places_files.named(
        text, Path(folder), repos.values(), Path.home(), rules.shut
    )
    beside = [*parcel.files, *parcel.own]
    if beside and Catalog().instances.get(instance) != "claudeAgent":
        raise Stays(f"only a thread on Claude takes files along ({beside[0].name})")
    ref, origin = str(strategy.get("baseRef") or ""), strategy.get("startFromOrigin")
    asked: Row = {
        **{"project": project["id"], "key": places_trip.key(now)},
        "branch": str(strategy.get("branch") or ""),
        "start": {
            id_: _commit(repo, ref, origin is not False)
            for id_, repo in repos.items()
            if id_ in project["repos"]
        },
    }
    way = machines.reach(machines.load(config)[ways[best]])
    came = places_trip.go(config, ways[best], way, asked, repos, parcel, TRIP_S)
    begin = {"baseRef": came["base"], "startFromOrigin": False}
    change: Row = {
        **{"environmentId": best, "projectId": project["id"], "modelSelection": model},
        "workspaceStrategy": strategy | begin,
    }
    if text:
        change["message"] = places_files.there(text, parcel, str(came["home"]))
    line = _line(all_, here, best, runs, ref, bool(parcel.files or parcel.own))
    return {"to": best, "why": "", "change": change, "line": line}


def _line(
    all_: World, here: str, to: str, runs: Counter[str], ref: str, files_: bool
) -> str:
    def said(id_: str) -> str:
        many = f"{runs[id_]} agent{'s' * (runs[id_] != 1)}"
        return f"{many} on {all_.offers[id_]['cores']} cores"

    name = all_.machines[to][0]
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
        if branch and _one(repo, far):
            _fetch(repo, branch)
        tried = [far, *tried]
    # T3 begins in a repository without this branch from what is checked out there.
    for one in (*tried, "HEAD"):
        if said := _one(repo, one):
            return said
    raise Stays(f"{repo.name} has no commit yet")


def _one(repo: Path, ref: str) -> str:
    with suppress(HarnessError):
        return own_changes.ask(
            repo,
            "rev-parse",
            "--verify",
            "--quiet",
            "--end-of-options",
            f"{ref}^{{commit}}",
        ).strip()
    return ""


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


# --- the hook ---------------------------------------------------------------------------------------------------------


def hook() -> None:
    """Before an agent of Claude opens a thread. It never stops the call: at worst it says nothing."""
    with suppress(HarnessError, OSError, ValueError, KeyError, TypeError):
        payload: object = json.loads(sys.stdin.buffer.read())
        thread = os.environ.get("T3CODE_THREAD_ID", "")
        if thread and isinstance(payload, dict):
            said = decide(paths.resolve(), cast(Row, payload), thread, time.time())
            if said:
                print(json.dumps(said))
