"""Where a thread or helper starts. Only an explicit auto can move work without a worktree."""

import os
import re
import subprocess
import time
from collections import Counter
from collections.abc import Callable, Collection, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import cache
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
    neighbours_list,
    neighbours_place,
    paths,
    places_files,
    places_trip,
    screen,
    shared,
    start_provider,
    threads,
)
from harness_core.catalog import (
    DEFAULT_MAX_AGE_HOURS,
    EFFORT_IDS,
    Catalog,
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
"""The processors that a running agent uses for its own commands: 22 agents used seven on 25 December 2026."""
NEAR: Final = 0.1
"""If another machine has only so little less to do than this one, the way there isn't worth it."""
BUSY: Final = 1.0
"""Prefer another eligible machine when the projected processor demand exceeds this level."""
READER_LIMIT: Final = 80
"""Leave the last fifth of every window for leads."""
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


class _Unknown(Stays):
    """There is no evidence for changing the caller's destination."""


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
    *,
    pinned: bool = False,
) -> Row | None:
    """Apply the owner's preference even when the destination is fixed and placement has no work to do."""
    tool = str(payload.get("tool_name", ""))
    if re.fullmatch(MATCHER, tool) or re.fullmatch(rf"mcp__t3[-_]code__{BULK}", tool):
        tool = tool.rsplit("__", 1)[-1]
    given = payload.get("tool_input")
    if tool not in (LAUNCH, DELEGATE, BULK) or not isinstance(given, dict):
        return None
    call = cast(Row, given)
    wish = start_provider.Preference() if pinned else start_provider.read(config, now)
    if tool == BULK:
        answer = _direct(config, wish, tool, call, thread, now)
    else:
        answer = _decide(config, payload, tool, call, thread, now, deadline, wish)
    notice = wish.warning
    if wish.provider and answer:
        changed = answer["hookSpecificOutput"].get("updatedInput")
        if changed:
            pairs = (
                zip(call["threads"], changed["threads"])
                if tool == BULK
                else [(call, changed)]
            )
            replacements = dict.fromkeys(
                line
                for before, after in pairs
                if (line := _replacement(before, after, tool != LAUNCH))
            )
            if replacements:
                targets = screen.line(", ".join(replacements), HINT // 2)
                notice = f"Harness changed {targets} (add a ‘Provider reason: …’ line to keep a named target)."
    if notice:
        answer = answer or _context("")
        inside = answer["hookSpecificOutput"]
        inside["additionalContext"] = (
            notice + " " + inside["additionalContext"]
        ).strip()
    return answer


def _replacement(before: Row, after: Row, helper: bool) -> str:
    old = start_provider.requested(before, helper)
    new = start_provider.requested(after, helper)
    if not old or not new:
        return ""
    source, destination = old["providerInstanceId"], new["providerInstanceId"]
    if source == destination and (not old["model"] or old["model"] == new["model"]):
        return ""

    def label(target: Row) -> str:
        instance, name = target["providerInstanceId"], target["model"]
        if not valid_selector(str(instance), str(name or "default")):
            return "the requested target"
        return f"{instance}/{name}" if name else instance

    return f"{label(old)} to {label(new)}"


def _offered(said: Row, requested: Row, now: float) -> bool:
    instance, model = requested["providerInstanceId"], requested["model"]
    if not model or account(said, instance, model, now):
        return False
    for row in said.get("fresh", {}).get("named", ()):
        if row["providerInstanceId"] == instance and row["model"] == model:
            return all(
                key == row["effort"] and value in row["tiers"]
                for key, value in requested.get("options", {}).items()
                if key in EFFORT_IDS or key == row["effort"]
            )
    return False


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
    for target in said.get("fresh", {}).get("writer", ()):
        instance = target["providerInstanceId"]
        if not account(said, instance, target["model"], now):
            eligible.setdefault(instance, target)
    named = requested["providerInstanceId"] if requested else ""
    if requested and named and (requested["model"] or requested["options"]):
        if not requested["model"] and named in eligible:
            requested = requested | {"model": eligible[named]["model"]}
        if _offered(said, requested, now):
            eligible[named] = requested
    if required:
        return eligible.get(provider, {})
    return (
        eligible.get(provider)
        or eligible.get(named)
        or eligible.get(original)
        or next(iter(eligible.values()), dict[str, Any]())
    )


def _direct(config: paths.HarnessPaths, wish: start_provider.Preference, tool: str, call: Row, thread: str, now: float) -> Row | None:  # fmt: skip
    """One snapshot for the whole call, including a batch with different projects and providers."""
    if not wish.provider:
        return None
    try:
        with neighbours.opened(config.state) as db:
            if not db:
                raise _Unknown("no list of projects")
            here = migration_view.kept(db, "here")["here"]["id"]
            world = neighbours_list.placement(db)
        own, parent = threads.about(thread)
        instance = parent.get("instanceId", "")
        projects = {
            (m, p["id"])
            for m, offer in world.offers.items()
            for p in offer.get("projects", ())
            if wish.covers(p["repos"])
        }
        offers: dict[str, Row] = {}
        warning = ""

        @cache
        def confirmed(machine: str) -> Row:
            from harness_core import goes_on

            said = offers[machine]
            if wish.provider not in said.get("providers", ()):
                return {}
            if machine == here:
                if wish.provider in goes_on.reserved_for_readers():
                    return {}
                catalog = Catalog(max_age_hours=DEFAULT_MAX_AGE_HOURS)
                return catalog.resolve(wish.provider, "default").get("target", {})
            for target in said.get("fresh", {}).get("writer", ()):
                if target["providerInstanceId"] == wish.provider:
                    return target
            return {}

        def change(one: Row) -> Row:
            nonlocal warning
            choice = start_provider.for_call(wish, one, instance)
            if not choice.provider or one.get("scratch"):
                return one
            helper = tool != LAUNCH
            dest = one.get("target", {}) if helper else one
            machine = dest.get("environmentId") or here
            if (machine, dest.get("projectId") or own) not in projects:
                return one
            if machine not in offers:
                said = world.offers[machine]
                if machine == here:
                    said = _local_limits(config, writers=True)
                elif now - world.machines[machine][2] > neighbours_place.FRESH_S:
                    said = {}
                offers[machine] = said
            target = writer(
                offers[machine],
                wish.provider,
                now,
                instance,
                start_provider.requested(one, helper, instance),
                required=choice.required,
            )
            if target.get("providerInstanceId") != wish.provider:
                warning = (
                    warning or f"{wish.provider} is unavailable for new work here."
                )
                if choice.required and not (target := confirmed(machine)):
                    warning = f"Harness could not confirm a model for {wish.provider}. T3 may use the caller's provider. Specify a {wish.provider} model to keep this request on {wish.provider}."
            if not target:
                return one
            return start_provider.apply(one, target, helper)

        updated = (
            call | {"threads": [change(one) for one in call["threads"]]}
            if tool == BULK
            else change(call)
        )
        if updated != call:
            return _context(warning, updatedInput=updated)
        return _context(warning) if warning else None
    except (_Unknown, KeyError, TypeError, AttributeError, *neighbours.broken()):
        return _context(
            "Could not verify the project or providers for the preference in starts.toml."
        )


def _decide(config: paths.HarnessPaths, payload: Row, tool: str, call: Row, thread: str, now: float, deadline: float, wish: start_provider.Preference) -> Row | None:  # fmt: skip
    end = min(deadline, time.monotonic() + 14) - 1
    asked = str(call.get("clientRequestId") or "")
    helper = tool == DELEGATE
    plan: object = call.get("target" if helper else "workspaceStrategy", {})
    strategy = cast(Row, plan) if isinstance(plan, dict) else {}
    destination = strategy if helper else call
    route = destination.get("environmentId", "")
    auto = route == machines.AUTO
    named = bool(route) and not auto
    worktree = (call.get("isolation") if helper else strategy.get("type")) == "worktree"
    fixed_place = not route and ("environmentId" in destination or not worktree)
    if fixed_place or (not auto and call.get("delegatedFrom")):
        return _direct(config, wish, tool, call, thread, now)
    request: Row = {"thread": thread, "tool": tool, "asked": asked, "auto": auto}

    def staying(row: Row) -> Row:
        local = _local_call(call, row) if auto else call
        if fallback := _direct(config, wish, tool, local, thread, now):
            inside = fallback["hookSpecificOutput"]
            row["warning"] = inside["additionalContext"]
            if updated := inside.get("updatedInput"):
                row["selected"] = start_provider.requested(updated, helper)
        return row

    def unchanged(why: str) -> Row | None:
        return _answer(call, staying(request | {"unknown": why}), auto)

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
    elif not helper and (
        strategy.get("type", "root") not in ("root", "worktree")
        or strategy.get("repositories")
    ):
        reason = "the call names a specific checkout or repository selection"
    else:
        reason = ""
    if reason and not auto:
        return _direct(config, wish, tool, call, thread, now)
    direct = _direct(config, wish, tool, call, thread, now) if named else None
    row: Row
    here = ""
    try:
        with neighbours.opened(config.state) as db:
            if not db:
                raise _Unknown("the list of machines is missing")
            kept = migration_view.kept(db, "here", "placed")
            placed: list[Row] = kept.get("placed", [])
            if not named and (one := _previous(placed, request)):
                return _answer(call, one, auto)
            here = kept.get("here", {}).get("id", "")
            if not here:
                raise _Unknown("the caller's machine is unknown")
            all_ = neighbours_list.placement(db)
            pending = reservations(db, now).values() if named else ()
            if not all_.offers.get(route if named else here):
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
        placing = (
            direct["hookSpecificOutput"].get("updatedInput", call) if direct else call
        )
        if helper and named:
            strategy = placing.get("target", strategy)
        order = _Order(placing, strategy, route, worktree, parent, here, now, end)
        if not named:
            request["reservation"] = places_trip.key(now)
        row = _place(config, order, thread, all_, ways, missing, request, pending, wish)
    except _Unknown as no:
        if named or not here:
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
    if named:
        advice = row.get("waits", "")
        if (hint := row.get("hint")) and time.monotonic() < deadline:
            with (
                suppress(*neighbours.broken()),
                neighbours.writing(config.state, 1) as db,
            ):
                if _first(db, "auto_hint", thread, now):
                    advice = hint
        if advice:
            direct = direct or _context("")
            inside = direct["hookSpecificOutput"]
            inside["additionalContext"] = screen.line(
                f"{inside['additionalContext']} {advice}".strip(), HINT
            )
        return direct
    empty: Row = {"at": now, **request, "change": {}, "line": ""}
    row = empty | row
    if wish.provider and (row.get("unknown") or (not auto and not row.get("to"))):
        staying(row)
    try:
        row = _note(config, row, now, deadline)
    except neighbours.broken():
        if auto and asked and not row.get("unknown"):
            row.update(
                to="", change={}, why="the decision could not be saved for a retry"
            )
    return _answer(call, row, auto)


def _context(line: str, **more: object) -> Row:
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "additionalContext": screen.line(line, HINT),
            **more,
        }
    }


def _refusal(why: str, until: float) -> str:
    if until:
        return f"No eligible machine has confirmed capacity for this model, so choose another model or retry after the next known reset at {day(until)}."
    if "still being placed" in why:
        return "This request is still being placed, so retry with its original clientRequestId when that call finishes."
    if "not yet reported model limits" in why:
        return "Automatic placement is waiting for a machine to report its model limits, so retry when its update finishes or select a model available here."
    if (
        "no current limit" in why
        or "no room left on its account" in why
        or "not signed in" in why
    ):
        return "No eligible machine reports enough capacity for this model, so check its usage in T3 or choose another available model."
    if "project" in why or "repositor" in why:
        return "Automatic placement cannot match the project, so supply its local projectId or name both the destination and its projectId."
    return f"Automatic placement failed ({screen.line(why, 300)}), so check available machines with `harness work place` and retry."


def _local_call(call: Row, row: Row) -> Row:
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
        if "local" in row:
            local["projectId"] = row["local"]
    return local


def _answer(call: Row, row: Row, auto: bool) -> Row | None:
    """Replay the selected target and destination together on a retry."""
    warning = row.get("warning", "")
    if selected := row.get("selected"):
        call = start_provider.apply(call, selected, row["tool"] == DELEGATE)
    if why := row.get("unknown"):
        line = f"{warning} Keeping the requested start because {why}.".strip()
        if auto:
            return _context(line, updatedInput=_local_call(call, row))
        return _context(line, updatedInput=call) if selected else _context(line)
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
        line = f"This stays here because {row['why'] or 'the previous decision has expired'}."
        if row.get("different"):
            line += " Use t3_thread_launch with a worktree to take the starting commit along."
        return _context(f"{warning} {line}".strip(), updatedInput=local)
    if row.get("tip"):
        warning += (
            "This helper stays here because T3 would start it elsewhere from another commit. "
            "For independent work, use t3_thread_launch with a worktree. Its commit travels along."
        )
    if selected or warning:
        return _context(warning.strip(), **({"updatedInput": call} if selected else {}))
    return None


def _previous(placed: Collection[Row], request: Row) -> Row | None:
    """A retry on another machine would start a second task. Older entries are all launches."""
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
    """Check and claim the hourly advice in the same short write transaction."""
    seen = migration_view.kept(db, key).get(key, {})
    told = {k: v for k, v in seen.items() if now - v < AGAIN_S}
    if thread in told:
        return False
    neighbours_list.keep(db, now, **{key: {**told, thread: now}})
    return True


def _note(config: paths.HarnessPaths, row: Row, now: float, deadline: float) -> Row:
    """Write down what was decided for a call. Only one decision counts, and another try may have made it meanwhile. A late
    answer has changed nothing in the call. A start here counts in the next burst. Without a decision the id can be used again
    once there is room, and with one a second try doesn't turn to this machine as long as its number is known."""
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
            held[key] = {k: row[k] for k in ("at", "to", "thread", "tool", "asked")} | {
                "reader": False
            }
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
        if (
            row.get("different")
            and not row.get("auto")
            and not late
            and _first(db, "advised", row["thread"], now)
        ):
            return row | {"tip": True}
        return row


def used(said: Row, instance: str, model: str, now: float) -> float | None:
    """The source already resolved model and vendor scopes with the roster's rules."""
    from harness_core import limits_read, roster_advice

    if instance not in said.get("providers", ()):
        return None
    return roster_advice.available(
        said.get("capacity", {}).get(instance, {}).get(version_key(model), []),
        said.get("read", {}).get(instance, 0),
        now,
        limits_read.OLD_S,
    )


def _until(said: Row, instance: str, model: str, limit: int) -> float:
    resets = [
        end
        for percent, end in said["capacity"][instance][version_key(model)]
        if percent >= limit
    ]
    return max(resets) if resets and all(resets) else 0.0


def account(said: Row, instance: str, model: str, now: float, limit: int = FULL) -> str:
    if instance not in said.get("providers", ()):
        return f"{instance} is not signed in"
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
    """Count once per snapshot, outside the reservation lock."""
    if readers:
        from harness_core import goes_on

        return Counter(
            m
            for (m, _), row in all_.people.items()
            if row["state"] in (*_RUNS, "waiting", "queued")
            and goes_on.reads(row["title"])
        )
    return Counter(m for (m, _), row in all_.people.items() if row["state"] in _RUNS)


def processor_counts(
    all_: World,
    now: float,
    ratings: Mapping[str, Row],
    runs: Counter[str],
    pending: Collection[Row] = (),
) -> Counter[str]:
    """Charge each live agent and promise to its host. Reader slots stay per login. A report can arrive between the clock and
    the list of the caller. Its load counts, and gives that login no new start."""
    counts = Counter(
        {
            m: n
            for m, n in runs.items()
            if m in all_.machines
            and now - all_.machines[m][2] <= neighbours_place.FRESH_S
        }
    )
    counts.update(row["to"] for row in pending)
    return _on_hosts(ratings, counts)


def promises(ratings: Mapping[str, Row], pending: Collection[Row]) -> Counter[str]:
    """Only starts still reserved in this store. Running agents already use measured RAM."""
    return _on_hosts(ratings, Counter(row["to"] for row in pending))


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
    if (
        used is None
        or not 0 <= used <= 100
        or not 0 <= now - when <= listener_cost.T3_WINDOW
    ):
        return None
    return used


def load(offer: Row, count: int, *, helper_at: float | None = None) -> float:
    """Projected share of processors after one more start, including this one."""
    cores = offer.get("cores", 0)
    cpu = (
        offer["busy"] / 100 + PER_AGENT * (count + 1) / cores if cores else float("inf")
    )
    if helper_at is not None:
        main = _main(offer, helper_at)
        if main is not None and main > listener_cost.T3_BUSY:
            return max(cpu, main / listener_cost.T3_BUSY)
    return cpu


class Rank(NamedTuple):
    """Order among eligible machines. A preference cannot hide a full or silent host."""

    busy: bool
    full: bool
    away: bool
    other_provider: bool
    secondary: bool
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
    """How well a machine fits. An offer can have fresh numbers of the CPU and the account when its sample has expired, or when
    its sender is older. Use of the CPU and waiting for it are two things. The agents at work are in the measured use already,
    so only promises and this start come on top, over all logins of the host. The share of free memory only ranks and admits
    nobody. What is scarcest breaks close calls."""
    pressure = max(measured, load(said, count))
    state = rating["state"]
    over = pressure > BUSY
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
            partly = (
                cpu * 100 >= rating["cpu_partly"] or spare < rating["memory_partly"]
            )
        pressure = max(pressure, cpu)
    tightness = 0.0 if over or state == "away" else rating["tightness"]
    bias = NEAR * (1 - 1 / (1 + tightness))
    cost = pressure + bias + 0.5 * (amount >= TIGHT)
    return Rank(
        over,
        state == "full",
        state == "away",
        not owner,
        not preferred,
        bool(said.get("last")),
        not over and partly,
        tightness == float("inf"),
        cost - (NEAR if nearby else 0),
        -spare,
    )


def reservations(db: Any, now: float) -> dict[str, Row]:
    """Short promises here, including requests from every other sender. Never relayed as thread data."""
    kept = migration_view.kept(db, "reservations").get("reservations", {})
    return {
        key: row for key, row in kept.items() if -FRESH_S < now - row["at"] < FRESH_S
    }


def release(config: paths.HarnessPaths, reservation: str) -> None:
    """Only a definite refusal frees a place early. A lost reply may have launched the thread."""
    if not reservation:
        return
    now = time.time()
    with neighbours.writing(config.state, 1) as db:
        held = reservations(db, now)
        if held.pop(reservation, None):
            neighbours_list.keep(db, now, reservations=held)


class _Choice(NamedTuple):
    machine: str
    project: str
    target: Row
    preferred: bool = False
    priority: int = 0
    pressure: float = 0.0
    allow_full: bool = False
    owner: bool = False


def _reserve(
    config: paths.HarnessPaths,
    all_: World,
    here: str,
    choices: Collection[_Choice],
    now: float,
    key: str,
    *,
    request: Row | None = None,
    reading: bool = False,
    confirming: bool = False,
    helper: bool = False,
    allow_busy: bool = False,
    allow_full: bool = False,
    ratings: Mapping[str, Row] | None = None,
) -> _Choice:
    """Serialize only recounting and claiming. No Git, T3, network or policy callbacks under the lock. Names and ratings are
    worked out before the lock. That busy processors are allowed says nothing about memory or I/O, which may have run short
    since the sender ranked. With no other machine left, one that turns out to be full on arrival gets the same answer as one
    that was known to be full before."""
    runs = running(all_)
    readers = running(all_, readers=True) if reading else Counter[str]()
    if ratings is None:
        ratings = machine_table.by_destination(all_.offers, now)
    runs = processor_counts(all_, now, ratings, runs)
    with neighbours.writing(config.state, 1) as db:
        held = reservations(db, now)
        prior = held.pop(key, None)
        local_reader = bool(prior and prior.get("local_reader"))
        if (
            confirming
            and reading
            and not (
                all_.offers[here]["takes"]
                or all_.offers[here]["reader_slots"]
                or local_reader
            )
        ):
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
        for one in choices:
            where = one.machine
            said = all_.offers[where]
            slots = said.get("reader_slots", 0)
            if reading and slots and readers[where] >= slots:
                continue
            target = one.target
            amount = used(said, target["providerInstanceId"], target["model"], now)
            if amount is None or amount >= (READER_LIMIT if reading else FULL):
                continue
            near = bool(request and not request["auto"] and where == here)
            count = runs[where] + pending[where]
            pressure = max(
                one.pressure,
                load(said, count, helper_at=now if reading or helper else None),
            )
            over = pressure > BUSY
            if over:
                if confirming and not reading and not allow_busy:
                    raise places_trip.Busy(pressure)
                if not allow_busy:
                    continue
            if (
                confirming
                and not (reading or allow_full)
                and ratings[where]["state"] == "full"
            ):
                raise Stays(
                    f"the receiving machine is full ({ratings[where]['reason']})"
                )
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
                    one._replace(pressure=pressure, allow_full=order.full),
                )
            )
        if not offers:
            raise Stays("no processor or reader place is free for this model")
        best = min(offers, key=lambda row: row[0])[1]
        if not confirming and not reading and len(offers) == 1:
            best = best._replace(allow_full=True)
        if (
            prior
            and not request
            and (prior["to"] != best.machine or prior["reader"] != reading)
        ):
            raise Stays("another launch already holds this place")
        held[key] = {
            "at": now,
            "to": best.machine,
            "reader": reading,
            "local_reader": local_reader
            if confirming
            else reading and best.machine == here,
            **{k: request[k] for k in ("thread", "tool", "asked") if request},
        }
        neighbours_list.keep(db, now, reservations=held)
        return best


def _local_limits(config: paths.HarnessPaths, *, writers: bool = False) -> Row:
    from harness_core import limits_read

    snapshot = Catalog()
    ready = snapshot.ready()
    result = {
        "providers": ready,
        **limits_read.said(snapshot, ready, state=config.state),
    }
    if writers:
        from harness_core import roster_advice

        result["fresh"] = roster_advice.placement_targets(snapshot)
    return result


def _local_sample(config: paths.HarnessPaths, all_: World, here: str) -> None:
    """The local minute reading can be newer than the last shared offer, even on an idle machine."""
    if own := all_.offers.get(here):
        with suppress(*neighbours.broken(), LookupError, TypeError):
            sample = machine_sample.cached(config)
            if sample and sample["at"] >= own.get("host", {}).get("at", 0):
                all_.offers[here] = own | {"host": sample}


def current(config: paths.HarnessPaths, all_: World, here: str) -> None:
    """During a rolling upgrade the last local report may predate model-scoped offers."""
    if own := all_.offers.get(here):
        updates = _local_limits(config) if not own.get("capacity") else {}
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
    expected: str = "",
    helper: bool = False,
    allow_busy: bool = False,
    allow_full: bool = False,
) -> None:
    """The receiving machine has the final say, including its own concurrent starts. A fallback needs the least free space too.
    A newer sample can take an offer back, and never loosens its limits."""
    if not reservation or len(reservation) > 80:
        raise Stays("it needs a placement reservation")
    with neighbours.opened(config.state) as db:
        if not db:
            raise Stays("no list of machines here")
        here = migration_view.kept(db, "here").get("here", {}).get("id", "")
        all_ = neighbours_list.placement(db)
    if not here or (expected and expected != here) or not all_.offers.get(here):
        raise Stays("the receiving machine cannot verify its offer")
    _local_sample(config, all_, here)
    try:
        rules = places_files.rules(config)
    except HarnessError as error:
        raise Stays("the receiving machine cannot read host.toml") from error
    if not rules.take and not reading:
        raise Stays("it takes no agents of others")
    sample = dict(all_.offers[here].get("host", {}))
    disk = neighbours_place.disk_room(config, sample=sample)
    if disk < 0:
        raise Stays("the receiving machine cannot measure the backing volume")
    said = all_.offers[here] = (
        all_.offers[here]
        | _local_limits(config, writers=not reading and "options" in target)
        | {
            "reader_slots": rules.reader_slots,
            "takes": rules.take,
            "disk": disk,
            "host": sample,
        }
    )
    sample = machine_table.fields(said.get("host"))
    at = machine_table.reading_time(sample.get("at"), now)
    if at and now - at < machine_sample.STALE:
        for resource in ("memory", "disk"):
            free = machine_table.number(sample.get(f"{resource}_free_gb"))
            if free is not None and (
                free < said[resource] or (resource == "memory" and said[resource] < 0)
            ):
                said[resource] = int(free)
    if why := neighbours_place.resources(all_, here, now):
        raise Stays(why)
    if (
        not reading
        and "options" in target
        and target not in said["fresh"]["writer"]
        and not _offered(said, target, now)
    ):
        raise Stays("the receiving machine no longer offers this writer")
    if why := account(
        said,
        target["providerInstanceId"],
        target["model"],
        now,
        READER_LIMIT if reading else FULL,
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
        confirming=True,
        helper=helper,
        allow_busy=allow_busy,
        allow_full=allow_full,
    )


def still(
    config: paths.HarnessPaths, target: Row, now: float, *, reservation: str
) -> str:
    """Reserve just before a reader starts. A local start confirms its existing reservation."""
    try:
        admit(
            config, target, now, reservation=reservation, reading=True, allow_busy=True
        )
    except Stays as no:
        return str(no)
    except (KeyError, TypeError, *neighbours.broken()):
        return "could not verify the receiving machine's capacity"
    return ""


def remote_project(
    config: paths.HarnessPaths,
    all_: World,
    here: str,
    projects: Mapping[str, Row],
    model: Row,
    now: float,
    provider: str = "",
) -> tuple[str, Row]:
    """A ticket with no checkout here starts at the receiver's own base. Reserve there before handing it out."""
    with neighbours.opened(config.state) as db:
        if not db:
            raise Stays("no list of machines here")
        ways = {
            m: name
            for m, name in db.execute("SELECT id, name FROM lines WHERE problem = ''")
        }
        ids = migration_view.kept(db, "offer").get("offer", {}).get("ids", {})
    stores = {id_: Path(path) for path, id_ in ids.items()}
    peers = machines.load(config)
    target = {
        "providerInstanceId": model.get("instanceId"),
        "model": model.get("model"),
    }
    choices: dict[str, _Choice] = {}
    for machine, project in projects.items():
        offered = all_.offers.get(machine, {})
        if not offered.get("takes") or neighbours_place.why_not(
            all_, machine, here, project["repos"], now
        ):
            continue
        if not (peer := peers.get(ways.get(machine, ""))):
            continue
        shut = machines.exclusions(config, peer)
        if any(not machines.permits(shut, stores.get(k)) for k in project["repos"]):
            continue
        if provider:
            target = writer(offered, provider, now, model.get("instanceId", ""))
            if not target:
                continue
        choices[machine] = _Choice(
            machine,
            project["id"],
            target,
            owner=bool(provider and target["providerInstanceId"] == provider),
        )
    key = places_trip.key(now)
    end = time.monotonic() + places_trip.TRIP_S
    why = "no reachable machine can take this project"
    while choices and (left := end - time.monotonic()) > 0:
        best = _reserve(
            config, all_, here, list(choices.values()), now, key, allow_busy=True
        )
        name = ways[best.machine]
        asked: Row = {
            "project": best.project,
            "key": key,
            "reservation": key,
            "destination": best.machine,
            "allow_busy": True,
            "allow_full": best.allow_full,
            "target": best.target,
            "v": places_trip.ROOT,
            "branch": "",
            "start": {},
            "repos": projects[best.machine]["repos"],
        }
        try:
            places_trip.go(
                config,
                name,
                machines.reach(peers[name]),
                asked,
                {},
                places_files.Parcel([], [], [], {}),
                left,
            )
            chosen = start_provider.model(best.target) if provider else model
            return best.machine, chosen
        except (shared.No, Stays, OSError) as exc:
            why = str(exc)
            release(config, key)
            del choices[best.machine]
    raise Stays(why)


@dataclass(frozen=True)
class Place:
    machine: str = ""
    project: str = ""
    target: Row = field(default_factory=dict[str, Any])
    until: float = 0.0
    why: str = ""
    reservation: str = ""


def reader(
    config: paths.HarnessPaths,
    repo: str,
    *,
    prefer: Row,
    wrote: Collection[str],
    may: Callable[[Row], bool],
    avoid: Collection[tuple[str, str]],
    now: float,
    project: str = "",
) -> Place:
    """A fresh, independent review. This is for actual dispatch, never a preview. The writer here can hand in before the first
    offer after an update."""
    from harness_core import consult, limits_read, receipts, roster_advice

    wish = start_provider.Preference() if prefer else start_provider.read(config, now)
    blocked = set(map(consult.normalize_provider, wrote))
    if not repo or not blocked or "unknown" in blocked:
        return Place(why="the repository or the writing providers are unknown")
    try:
        with neighbours.opened(config.state) as db:
            if not db:
                return Place(why="no list of machines yet")
            kept = migration_view.kept(db, "here", "offer")
            here = kept["here"]["id"]
            all_ = neighbours_list.placement(db)
            ways = {
                m: name
                for m, name in db.execute(
                    "SELECT id, name FROM lines WHERE problem = ''"
                )
            }
        stores = {id_: Path(path) for path, id_ in kept["offer"]["ids"].items()}
        _local_sample(config, all_, here)
        home = all_.offers.get(here, {})
        local = [p for p in home.get("projects", ()) if repo in p["repos"]]
        local = [p for p in local if p["id"] == project] or local
        if len(local) != 1:
            return Place(why="the repository does not identify one project here")
        wanted = set(local[0]["repos"])
        if wish.covers(wanted) or not home.get("fresh"):
            snapshot = Catalog()
            ready = snapshot.ready()
            all_.offers[here] = {
                **home,
                "providers": ready,
                "fresh": roster_advice.placement_targets(snapshot),
                "reader_slots": places_files.rules(config).reader_slots,
                **limits_read.said(snapshot, ready, state=config.state),
            }
        peers = machines.load(config)
        chosen: list[_Choice] = []
        resets: list[float] = []
        trouble: set[str] = set()
        for machine, said in all_.offers.items():
            if not said or not (
                machine == here or said.get("takes") or said.get("reader_slots")
            ):
                continue
            if machine != here:
                peer = peers.get(ways.get(machine, ""))
                if not peer:
                    continue
                shut = machines.exclusions(config, peer)
                if any(not machines.permits(shut, stores.get(k)) for k in wanted):
                    continue
            why = (
                neighbours_place.resources(all_, here, now)
                if machine == here
                else neighbours_place.why_not(all_, machine, here, wanted, now)
            )
            if why:
                trouble.add(why)
                continue
            matched = (
                local[0]
                if machine == here
                else neighbours_place.project_of(said, wanted)
            )
            if not matched or set(matched["repos"]) != wanted:
                continue
            offered = list[Row](said.get("fresh", {}).get("review", ()))
            preferred = (
                bool(prefer)
                and prefer.get("environmentId", machine) == machine
                and prefer.get("projectId", matched["id"]) == matched["id"]
                and version_key(prefer.get("model", ""))
                in said.get("capacity", {}).get(prefer.get("providerInstanceId"), {})
            )
            if preferred:
                offered.insert(
                    0,
                    {
                        k: prefer[k]
                        for k in ("providerInstanceId", "model", "options")
                        if k in prefer
                    },
                )
            for index, target in enumerate(offered):
                instance, model = target["providerInstanceId"], target["model"]
                if (machine, instance) in avoid or not may(target):
                    continue
                families = receipts.resolve_model_families(instance, model=model)
                if not families or blocked.intersection(
                    map(consult.normalize_provider, (instance, *families))
                ):
                    continue
                if why := account(said, instance, model, now, READER_LIMIT):
                    trouble.add(why)
                    if (
                        amount := used(said, instance, model, now)
                    ) is not None and amount >= READER_LIMIT:
                        if until := _until(said, instance, model, READER_LIMIT):
                            resets.append(until)
                    continue
                chosen.append(
                    _Choice(
                        machine,
                        matched["id"],
                        target,
                        preferred and index == 0,
                        index,
                        owner=wish.covers(wanted) and instance == wish.provider,
                    )
                )
        if not chosen:
            reason = (
                "; ".join(sorted(trouble))
                or "check the review policy and machine offers"
            )
            return Place(
                until=min(resets, default=0.0),
                why=screen.line("No independent reader available. " + reason, HINT),
            )
        key = places_trip.key(now)
        choice = _reserve(
            config, all_, here, chosen, now, key, reading=True, allow_busy=True
        )
        return Place(choice.machine, choice.project, choice.target, reservation=key)
    except Stays as no:
        return Place(why=str(no))
    except (TypeError, KeyError, *neighbours.broken()):
        return Place(
            why="could not verify the project, review policy or current account limits"
        )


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
            raise _Unknown("it is unclear which provider should run the helper")
    instance = instance or own
    name = target.get("model") or (parent.get("model") if instance == own else None)
    if not instance or not name:
        raise _Unknown("the helper has no known provider and model")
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
    pending: Collection[Row] = (),
    wish: start_provider.Preference = start_provider.Preference(),
) -> Row:
    """Find the machine for a new thread and begin there. A named place goes by the id of the project over there, and not by
    ours. A start here needs the same base and the same warning as a trip, and takes a place also if the processors are busy. A
    small lead counts only between two of the same kind. A busy machine is asked again only if all others have no room. The
    newest limits here may say something else than the last offer."""
    call, strategy, route, worktree, parent, here, now, end = order
    rules = places_files.rules(config)
    own, model = threads.about(thread)
    wish = start_provider.for_call(wish, call, model.get("instanceId", ""))
    wanted = str((strategy if parent else call).get("projectId") or own)
    auto = route == machines.AUTO
    named = bool(route) and not auto
    if auto:
        current(config, all_, here)
    else:
        _local_sample(config, all_, here)
    requested = route if named else here
    provider = ""
    if (
        not named
        and wish.provider
        and any(
            p["id"] == wanted and wish.covers(p["repos"])
            for p in all_.offers[here]["projects"]
        )
    ):
        provider = wish.provider
    if provider:
        all_.offers[here] = all_.offers[here] | _local_limits(config, writers=True)
    elif parent:
        model = _helper_model(strategy, model)
    else:
        model = call.get("modelSelection") or model
    instance, name = str(model.get("instanceId", "")), str(model.get("model", ""))
    chosen_model = (
        start_provider.requested(call, bool(parent), instance) if provider else {}
    )
    if not provider and (not instance or not name):
        raise _Unknown("the model is unknown")
    offered = all_.offers[requested]
    amount = used(offered, instance, name, now)
    if amount is None and not provider:
        raise _Unknown(
            f"there is no current model-specific limit for {instance} {name}"
        )
    if route == here:
        return {}
    if named and (offer := all_.offers.get(route)):
        if why := account(offer, instance, name, now):
            return {
                "waits": f'{all_.machines[route][0]} has {why}. Check its limits or use environmentId "auto" with a machine that has room.'
            }
    if named and wanted != own:
        remote = next(
            (p for p in all_.offers[route]["projects"] if p["id"] == wanted), None
        )
        local = (
            neighbours_place.project_of(all_.offers[here], remote["repos"])
            if remote
            else None
        )
        if not local:
            raise _Unknown("the named project cannot be matched here")
        wanted = local["id"]
    if parent and wanted != own and not (auto and not worktree):
        raise Stays("the helper names a different project")
    mine = next(
        (one for one in all_.offers[here]["projects"] if one["id"] == wanted), None
    )
    projects = dict(threads.for_work()[0])
    folder = projects.get(wanted)
    if not mine or not folder or not mine["repos"]:
        raise _Unknown("the project has no confirmed repository identity")
    ids = {*mine["repos"]}
    ratings = machine_table.by_destination(all_.offers, now)
    runs = processor_counts(all_, now, ratings, running(all_))
    promised = promises(ratings, pending) if named else Counter[str]()
    runs.update(promised)
    stores: dict[str, Path] = {}
    repos = places_trip.repositories(config, Path(folder), stores) if ids else {}
    peers = machines.load(config)
    if parent and (repos.keys() != ids or len(ids) != len(mine["repos"])):
        raise _Unknown("the repositories of the parent are unclear")
    if worktree and not parent and not named:
        request.update(
            neighbours_place.cached_start(config, repos.values(), strategy, now)
        )
    choices: dict[str, Row] = {}
    target = {"providerInstanceId": instance, "model": name}

    resets: list[float] = []
    targets: dict[str, Row] = {}

    def limit(said: Row, where: str) -> str:
        if provider:
            selected = writer(
                said, provider, now, instance, chosen_model, required=wish.required
            )
            if not selected:
                return "no eligible writer is available"
            targets[where] = selected
            return ""
        why = account(said, instance, name, now)
        if (
            why
            and (amount := used(said, instance, name, now)) is not None
            and amount >= FULL
        ):
            if until := _until(said, instance, name, FULL):
                resets.append(until)
        return why

    def pressure(k: str) -> float:
        return load(all_.offers[k], runs[k], helper_at=now if parent else None)

    def cannot(id_: str) -> str:
        """Project and account checks cost no reservation. A named route remains advice only. The id and the folder here are
        known also for a project without Git."""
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
            if not said.get("takes"):
                return "it takes no agents of others"
            shut = machines.exclusions(config, peer)
            allowed = {k for k in repos if machines.permits(shut, stores.get(k))}
        wanted = allowed if parent else ids
        if why := neighbours_place.why_not(all_, id_, here, wanted, now):
            return why
        project = neighbours_place.project_of(said, wanted)
        assert project
        its = project["repos"]
        if parent and worktree and sorted(its) != sorted(allowed):
            if absent := allowed - set(its):
                return f"{', '.join(repos[k].name for k in sorted(absent))} not there"
            return "it has a different set of repositories"
        if (provider and not wish.covers(its)) or ids.intersection(its) - allowed:
            return "by the settings here it gets nothing of this project"
        if why := limit(said, id_):
            return why
        if not auto and pressure(id_) > BUSY:
            return "no processor room"
        choices[id_] = project
        return ""

    nots = {id_: why for id_ in all_.machines if (why := cannot(id_))}
    if named:
        alternatives = [
            k for k in choices if k != route and not all_.offers[k].get("last")
        ]
        if not alternatives or not all_.offers.get(route):
            return {}

        def advice(k: str) -> Rank:
            offer = all_.offers[k]
            return rank(
                offer,
                runs[k],
                used(offer, instance, name, now) or 0,
                rating=ratings[k],
                pending=promised[k],
                measured=pressure(k),
            )

        better = min(alternatives, key=lambda k: (advice(k), k))
        best, chosen = advice(better), advice(route)
        if best >= chosen or best.away or best.full:
            return {}
        if best[:-2] == chosen[:-2] and best.load > chosen.load - NEAR:
            return {}

        def describe(id_: str) -> str:
            offer = all_.offers[id_]
            rating = ratings[id_]
            info = f"{rating['state']}, {rating['reason']}, {load(offer, runs[id_]):.0%} projected CPU load"
            if parent and (main := _main(offer, now)) is not None:
                info += f", T3 main thread {main:.1f}%"
            return f"{all_.machines[id_][0]} has {_count(all_, runs, id_)} ({info})"

        return {
            "hint": f'{describe(route)} and {describe(better)}, so try environmentId "auto" next time.'
        }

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
        }

    prepared: places_files.Parcel | None = None
    starts: dict[str, str] = {}
    different = False
    measured: dict[str, float] = {}
    while choices:
        if time.monotonic() >= end:
            raise Stays("no time left to confirm a place")
        candidates = [
            _Choice(
                k,
                p["id"],
                targets.get(k, target),
                preferred=bool(chosen_model and targets[k] == chosen_model),
                pressure=measured.get(k, 0.0),
                owner=bool(provider and targets[k]["providerInstanceId"] == provider),
            )
            for k, p in choices.items()
        ]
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
            allow_busy=True,
        )
        best = choice.machine
        over = choice.pressure > BUSY
        warning = (
            (
                "All eligible machines have busy processors or a busy T3 main thread. Starting on the best available one. "
                if parent
                else "Every eligible machine has busy processors. Starting on the best available one. "
            )
            if over
            else ""
        )
        if provider and not choice.owner:
            warning += f"{provider} is unavailable for this start. "
        if best == here:
            latest = _local_limits(config, writers=bool(provider))
            if not provider and used(latest, instance, name, now) is None:
                raise _Unknown(
                    f"there is no current model-specific limit for {instance} {name}"
                )
            if why := limit(latest, here):
                nots[best] = why
                del choices[best]
                continue
            if provider and targets[here] != choice.target:
                all_.offers[here] = all_.offers[here] | latest
                continue
            return stays(True, different) | {
                "warning": warning + request.get("warning", ""),
                "selected": targets.get(here),
            }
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
                needed = {
                    k
                    for peer, project in choices.items()
                    if peer != here
                    for k in project["repos"]
                }
                starts = _starts(
                    {k: repo for k, repo in repos.items() if k in needed}, strategy, end
                )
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
                request["reservation"],
                allow_busy=over,
                allow_full=choice.allow_full,
                selected=choice.target if provider else None,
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
            return {"to": best, "why": "", "change": change, "line": warning + line}
        except places_trip.Busy as busy:
            if auto and not over and busy.load > BUSY:
                measured[best] = busy.load
                continue
            nots[best] = str(busy)
        except places_trip.Different as no:
            different = True
            if not auto and not provider:
                return {
                    "to": "",
                    "why": str(no),
                    "different": pressure(best) < pressure(here),
                }
            nots[best] = "T3 would start the helper from a different commit"
        except (Stays, shared.No, HarnessError, OSError) as exc:
            if not auto and not provider:
                raise
            why = (
                str(exc)
                if isinstance(exc, (Stays, shared.No))
                else "could not check the project"
            )
            nots[best] = why.removeprefix(f"{ways[best]} says: ").removeprefix(
                f"{ways[best]}: "
            )
        del choices[best]
    return stays(False, different)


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
    reservation: str,
    *,
    allow_busy: bool,
    allow_full: bool,
    selected: Row | None,
) -> tuple[Row, places_files.Parcel]:
    """T3 owns the task of a helper, its place in the Lineage and its end, so that goes on with the tool that was called."""
    call, strategy, _, worktree, parent, here, now, end = order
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
        "allow_busy": allow_busy,
        "allow_full": allow_full,
        "destination": best,
        "target": selected
        or {"providerInstanceId": model["instanceId"], "model": model["model"]},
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
        if selected:
            strategy = start_provider.apply(call, selected, True)["target"]
        change = {"target": strategy | destination}
    else:
        begin = (
            {"baseRef": came["base"], "startFromOrigin": False}
            if worktree
            else {"type": "root"}
        )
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
    """The commit that T3 would begin from here. With `origin` it is the newest one of the server, if that has this branch. An
    old copy has to do without a network, and `cached_start` says how old it is. Without this branch T3 begins from what is
    checked out there."""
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
