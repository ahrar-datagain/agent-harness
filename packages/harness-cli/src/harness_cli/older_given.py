"""The replies to an older fault and the registration of a mender."""

import argparse
import json
import sqlite3
import sys
import time
from collections.abc import Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

from harness_core import (
    desk,
    older,
    older_given,
    own_changes,
    paths,
    places_trip,
    readings,
    threads,
    who_hears,
    words,
)
from harness_core.errors import HarnessError
from harness_core.threads import Address


def _commit(
    config: paths.HarnessPaths, world: desk.World, one: older.Fault, name: str
) -> str:
    """The original file proves a local repair. A sibling repository needs the explicit fault number."""
    if not older.COMMIT.fullmatch(name):
        raise ValueError("Give the commit number of the repair.")
    local = places_trip.repositories(config, Path.cwd())
    repo = local.get(one.repo) or older.folder(config.state, one.repo)
    if not repo or not (tip := places_trip.resolve_ref(repo, name)):
        projects = older.projects(world)
        project = projects.get(one.repo, one.repo)
        found: set[str] = set()
        # harness: allow-loop-io one commit in the repositories of this project
        for key, folder in (older.repositories(config.state) | local).items():
            if key == one.repo or projects.get(key, key) != project:
                continue
            if number := places_trip.resolve_ref(folder, name):
                body = own_changes.ask(
                    folder,
                    "log",
                    "-1",
                    "--no-show-signature",
                    "--format=%B",
                    number,
                    "--",
                )
                if any(one.id in row.split() for row in older.MENDS.findall(body)):
                    found.add(number)
        if len(found) == 1:
            return found.pop()
        if found:
            raise ValueError(
                "More than one commit matches. Give the full commit number."
            )
        raise ValueError(
            f"No matching repair here. In another repository of this project, the commit must name `Mends: {one.id}`."
        )
    changed = own_changes.ask(
        repo,
        "diff-tree",
        "--root",
        "-m",
        "--no-commit-id",
        "-r",
        "--no-renames",
        "--name-only",
        "-z",
        tip,
        "--",
    )
    if not {one.path, *(pair[0] for pair in one.names)}.intersection(
        changed.split("\0")
    ):
        raise ValueError(f"That commit did not change {one.path} or its earlier name.")
    return tip


def _until(text: str, now: float) -> float:
    """A clock without a date means the next occurrence on the owner's clock."""
    zone = words.zone()
    then = datetime.fromtimestamp(now, zone)
    try:
        if len(text) <= 5:
            clock = datetime.strptime(text, "%H:%M").time()
            at = datetime.combine(then.date(), clock, zone)
            if at <= then:
                at += timedelta(days=1)
        elif "-" in text:
            at = datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=zone)
        else:
            at = datetime.strptime(f"{then.year} {text}", "%Y %d %b %H:%M").replace(
                tzinfo=zone
            )
            if at.month < then.month:
                at = at.replace(year=then.year + 1)
    except ValueError:
        raise ValueError(
            "Give the time as HH:MM or YYYY-MM-DD HH:MM on the owner's clock."
        ) from None
    if at <= then:
        raise ValueError("The new time must be in the future.")
    return at.timestamp()


def _register(
    config: paths.HarnessPaths, world: desk.World, mine: Address, now: float
) -> str:
    folder = threads.own_worktree(mine[1])
    look = threads.look(now)
    thread = (
        next((item for item in look.threads if item.id == mine[1]), None)
        if look and not look.trouble
        else None
    )
    if not folder or not thread or thread.parent:
        raise ValueError("A mender needs a top level thread in its own worktree.")
    _, lead = desk.lead_of(config.state, world, mine)
    if not lead or lead == mine:
        raise ValueError("No lead found. The subject lead must start the mender.")
    repos = places_trip.repositories(config, folder[0])
    if not repos:
        raise ValueError("No repository found in the mender's worktree.")
    page = older_given.page(config.state, mine)
    working = any(
        not g.over and g.who and threads.follow(world.moves, g.who) == mine
        for g in older.groups(config.state, world, now).values()
    )
    older.register(config.state, mine, world.now(lead), min(repos), now)
    return (
        f"You are the mender. Write on your page `{page}` now everything still in your hands outside these groups. "
        "Include tickets and dates, branches, who is waiting and what was agreed. "
        "An automatic group begins with an empty memory and this page is all that stays. "
        "Work given by hand keeps the conversation."
        + ("" if working else " Then end this turn.")
    )


def _target(
    world: desk.World, thread: str, repos: set[str], machine: str = ""
) -> Address:
    """A settled helper may be absent from the open list. Its lead can still name it explicitly."""
    if machine:
        machine = machine.strip()
        if machine != world.here and machine not in world.machines:
            matches = [
                key
                for key, (name, _) in world.told.items()
                if machine and name == machine
            ]
            if len(matches) != 1:
                raise ValueError("Name one known machine or give its environment ID.")
            machine = matches[0]
        who = desk.address(machine, thread)
        who = threads.follow(world.moves, who)
    else:
        who_hears.fresh(world)
        choices = [who for who in world.states if who[1] == thread]
        if len(choices) != 1:
            raise ValueError(
                "Name the machine with --at MACHINE or write Who: THREAD on MACHINE in the file."
            )
        who = choices[0]
    if (
        who in world.states
        and who in world.repos
        and not repos.issubset(world.repos[who])
    ):
        raise ValueError(
            "The thread's folder needs all the repositories for this repair."
        )
    return who


def _warning(world: desk.World, who: Address, now: float) -> str:
    """An absent thread can be a real, settled helper. Never undo the assignment for that."""
    machine, thread = who
    name, last = world.told.get(machine, ("", 0))
    if machine != world.here and now - world.listed.get(machine, last) >= older.AWAY_S:
        return f"Nobody can check {thread} on {name or machine} right now. The assignment stands."
    if who not in world.states:
        return f"{name or machine} has no open thread named {thread}. That is expected for a finished helper. Otherwise check the name."
    return ""


def _day(opts: argparse.Namespace, now: float) -> tuple[float, str]:
    if not opts.until:
        return older_given.group_day(now, words.zone()), "Given by the lead"
    if len(opts.until) > 2 or (len(opts.until) == 1 and not opts.to):
        raise ValueError("Give the new time and a reason.")
    why = (
        desk.clean(opts.until[1], "why the day has changed")
        if len(opts.until) == 2
        else "Given by the lead"
    )
    return _until(opts.until[0], now), why


class _Book(Protocol):
    now: float
    world: desk.World
    groups: dict[str, older.Group]
    faults: dict[str, older.Fault]


def _manual(
    world: desk.World,
    group: older.Group,
    rows: list[older.Fault],
    thread: str,
    now: float,
    due: float,
    reason: str,
    machine: str = "",
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    who = _target(world, thread, {f.repo for f in rows}, machine)
    if who in {threads.follow(world.moves, x) for x in group.passed}:
        raise ValueError("That thread returned this group. Give it to somebody else.")
    same = group.manual and group.who == who
    updates = dict(
        who=who,
        since=group.since if same else now,
        due=due,
        asked=0,
        why=reason,
        manual=True,
        unheard=group.unheard if same else 0,
    )
    changes = {
        f.id: dict(
            who=who,
            since=f.since if same and f.who == who else now,
            due=due,
            asked=0,
            told=f.told if same and f.who == who else 0,
            why=older_given.GIVEN,
            manual=False,
            unheard=0,
        )
        for f in rows
        if f.state == older.OPEN and (not f.who or f.who in (group.who, who))
    }
    return updates, changes


def reserve(book: _Book, key: str, who: str, until: str) -> str:
    """A named group in a file is assigned in the transaction that takes the file in."""
    rows = [f for f in book.faults.values() if f.group == key]
    group = book.groups[key]
    try:
        due = (
            _until(until, book.now)
            if until
            else older_given.group_day(book.now, words.zone())
        )
        thread, _, machine = who.partition(" on ")
        fields, changes = _manual(
            book.world, group, rows, thread, book.now, due, "Given in the file", machine
        )
    except ValueError as exc:
        raise desk.No("older_bad_assignment", str(exc)) from None
    book.groups[key] = group._replace(**fields)
    for id_, change in changes.items():
        book.faults[id_] = book.faults[id_]._replace(**change)
    return _warning(book.world, fields["who"], book.now)


def _group(
    opts: argparse.Namespace,
    state: Path,
    world: desk.World,
    mine: Address,
    now: float,
    group: older.Group,
    lines: list[older.Fault],
    crew: dict[Address, older.Mender],
) -> str:
    if group.over or not lines:
        raise ValueError("This group is closed.")
    first = lines[0]
    rows = lines
    # A lead can name the writer of a group awaiting publication. Keep the commit and its author on each repaired line.
    lines = [f for f in lines if f.state == older.OPEN]
    previous = threads.follow(world.moves, group.who) if group.who else None
    if previous and previous not in crew and not group.manual:
        previous = world.now(previous)
    updates: dict[str, Any]
    warning = ""
    if opts.verb == "back":
        urgent = previous is None and mine in crew and any(f.who == mine for f in lines)
        if previous != mine and not urgent:
            raise ValueError("Only the person with this group can return it.")
        reason = desk.clean(opts.reason, "why it belongs elsewhere")
        updates = dict(
            who=None,
            since=0,
            due=0,
            asked=0,
            why=reason,
            passed=(*group.passed, mine),
            manual=False,
            unheard=0,
        )
        changes = {
            f.id: dict(
                who=None,
                since=now,
                due=0,
                asked=0,
                told=0,
                why=reason,
                unheard=0,
                manual=False,
            )
            for f in lines
            if f.who == mine or f.who == group.who
        }
        text = "Returned. Another mender will take it."
    elif opts.verb == "give":
        due, reason = _day(opts, now)
        if opts.to:
            if mine != older.owner(state, world, group, first) and (
                not group.lead or mine != world.now(group.lead)
            ):
                raise ValueError("Only a lead of this group can name its writer.")
            updates, changes = _manual(
                world, group, rows, opts.to, now, due, reason, opts.at
            )
            warning = _warning(world, updates["who"], now)
            if group.manual and previous == updates["who"] and not opts.until:
                return f"Group {group.id} already belongs to this thread. {warning}".rstrip()
        else:
            if previous != mine:
                raise ValueError("Only the person with this group can change its day.")
            updates = dict(due=due, why=reason, asked=0)
            changes = {
                f.id: dict(due=due, asked=0)
                for f in lines
                if f.who == group.who and f.due == group.due
            }
        text = f"Due {datetime.fromtimestamp(due, words.zone()):%d %b %H:%M}."
    else:
        raise ValueError("Give a fault number for this reply.")
    older.say_many(state, changes, now, groups={group.id: updates})
    return f"Group {group.id}. {text} {warning}".rstrip()


def _do(opts: argparse.Namespace, now: float) -> str:
    config, mine = paths.resolve(), desk.me()
    state = config.state
    world = desk.world(state, mine[0])
    if opts.verb == "mender":
        if opts.stop:
            count = older.unregister(state, world, mine, now)
            return f"You are no longer a mender. Automatic groups returned: {count}. Work given by hand stays with you."
        return _register(config, world, mine, now)
    all_ = older.known(state, world, now)
    groups = older.groups(state, world, now)
    crew = {m.who: m for m in older.menders(state, world)}
    if opts.verb == "give" and not opts.to:
        if opts.at:
            raise ValueError("--at needs --to THREAD.")
        if not opts.until:
            raise ValueError("Name the thread or the new time.")
    if opts.id in groups and opts.verb in ("give", "back"):
        lines = [
            f
            for f in all_.values()
            if f.group == opts.id and f.state in (older.OPEN, older.MENDED)
        ]
        return _group(opts, state, world, mine, now, groups[opts.id], lines, crew)
    if not (one := all_.get(opts.id)):
        raise ValueError("No such fault. See `harness older --all`.")
    if one.state not in (older.OPEN, older.LIES) and not (
        opts.verb == "mended" and one.state == older.MENDED
    ):
        raise ValueError(
            f"That fault is already {one.state}. See `harness older --all`."
        )
    group = groups.get(one.group)
    owner = None
    if one.who:
        named = one.manual or group and group.manual and group.who == one.who
        owner = threads.follow(world.moves, one.who) if named else world.now(one.who)
    leads = mine == older.owner(state, world, group, one)
    if group and group.rest and opts.verb in ("give", "no", "mended"):
        leads = (
            leads
            or mine == older.subject(state, world, one)
            or bool(group.lead and mine == world.now(group.lead))
        )
    owns = (
        owner == mine
        or one.state == older.LIES
        and any(who == mine for who, _ in older.at_it(world, one))
    )
    if not owns and not leads:
        raise ValueError(
            "Only the person who has this fault or the subject lead can change it."
        )
    changes: dict[str, Any]
    if opts.verb == "mended":
        tip = _commit(config, world, one, opts.commit)
        if one.state == older.MENDED and one.commit == tip:
            return f"{one.id}. Repair {tip} is already waiting for publication."
        changes = dict(state=older.MENDED, commit=tip, over=now)
        text = f"Repair {tip} recorded. The fault closes when the repair is published."
    elif opts.verb == "no":
        changes = dict(
            state=older.NOT, why=desk.clean(opts.reason, "why it is no fault"), over=now
        )
        text = "Closed as no fault."
    elif opts.verb == "back":
        if one.state == older.LIES:
            raise ValueError("This stays at its place. Nobody owns it.")
        if group and group.who == mine:
            raise ValueError(
                f"Return this whole group with `harness older back {group.id} REASON`, or move this line with `harness older group ID --to GROUP`."
            )
        changes = dict(
            who=None,
            since=now,
            due=0,
            why=desk.clean(opts.reason, "why it belongs elsewhere"),
            told=0,
            asked=0,
            manual=False,
            unheard=0,
        )
        if not one.group and one.weight not in readings.WEIGHTS:
            changes["state"] = older.LIES
            text = "Returned to its place in the code."
        else:
            text = "Returned to the subject for a mender."
    elif not opts.to:
        if not owns or not owner:
            raise ValueError("Only the person who has it can move its day.")
        if group and owner == group.who and one.due == group.due:
            raise ValueError(f"Give the new day for the whole group {group.id}.")
        due, reason = _day(opts, now)
        changes = dict(due=due, asked=0, why=reason)
        text = f"New time {datetime.fromtimestamp(due, words.zone()):%d %b %H:%M}."
    else:
        if not leads:
            raise ValueError("Only the subject lead can give it to another thread.")
        target = _target(world, opts.to, {one.repo}, opts.at)
        changes, load = older_given.assigned(all_, one, target, now)
        if opts.until:
            due, why = _day(opts, now)
            changes.update(due=due, why=why)
        text = " ".join(
            filter(
                None, ("Given to the named thread.", load, _warning(world, target, now))
            )
        )
    older.say(state, one.id, now, **changes)
    return f"{one.id}. {text}"


def run(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(prog="harness older", allow_abbrev=False)
    sub = parser.add_subparsers(dest="verb", required=True)
    for verb in ("mended", "no", "back", "give", "mender"):
        command = sub.add_parser(verb, allow_abbrev=False)
        command.add_argument("--json", action="store_true")
        if verb == "mender":
            command.add_argument(
                "--stop",
                action="store_true",
                help="Stop taking groups automatically and return unfinished automatic groups.",
            )
        else:
            command.add_argument("id", metavar="ID")
        if verb == "mended":
            command.add_argument("--commit", required=True)
        elif verb in ("no", "back"):
            command.add_argument("reason")
        elif verb == "give":
            command.add_argument("--to", metavar="THREAD")
            command.add_argument(
                "--at",
                default="",
                metavar="MACHINE",
                help="Machine name or environment ID for a thread missing from the open list.",
            )
            command.add_argument("--until", nargs="+", metavar="TIME_OR_REASON")
    opts = parser.parse_args(argv)
    try:
        text = _do(opts, time.time())
    except (ValueError, OSError, sqlite3.Error, HarnessError) as exc:
        message = (
            exc.said
            if isinstance(exc, desk.No)
            else str(exc)
            if isinstance(exc, ValueError)
            else f"The change could not be recorded ({type(exc).__name__}). Try again."
        )
        if opts.json:
            print(json.dumps({"ok": False, "error": message}))
        else:
            print(f"harness older: {message}", file=sys.stderr)
        return 3
    print(json.dumps({"ok": True, "text": text}) if opts.json else text)
    return 0
