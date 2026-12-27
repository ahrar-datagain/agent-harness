"""Tickets show by themselves what is happening. Here you see what the program would write, and why something hasn't arrived.

Nobody has to call it: an agent says what it says anyway, and the ticket follows. A lead can keep a project out until they have looked."""

import argparse
import json
import time
from collections.abc import Sequence

from harness_core import (
    colophon_tickets,
    desk,
    older_board,
    paths,
    threads,
    ticket_facts,
    ticket_of,
    ticket_shows,
    ticket_stays,
    ticket_writer,
)
from harness_core.neighbours import since


def _key(named: str) -> str:
    key = named.strip().upper()
    if not colophon_tickets.ISSUE_KEY_RE.fullmatch(key):
        raise SystemExit(f"{named} is no ticket. One looks like ABC-12.")
    return key


def _project(named: str) -> str:
    key = named.strip().upper()
    if not colophon_tickets.PROJECT_KEY_RE.fullmatch(key):
        raise SystemExit(f"{named} is no key of a project. One looks like ABC.")
    return key


def _closed(key: str) -> str:
    """Whether anything is written there at all. Only for whoever looks, so without an answer the rest is shown all the same."""
    try:
        there = colophon_tickets.call(["issue", "view", key, "--json"])
        if there["status_category"] == "done":
            return f"{key} is closed, so nothing is written there any more. While it was open it would have said:"  # fmt: skip
    except ticket_writer.BROKEN:
        return f"Whether {key} is still open can't be seen right now. A closed ticket is left as it is."  # fmt: skip
    return ""


def _show(config: paths.HarnessPaths, key: str, now: float) -> int:
    world = desk.world(config.state, threads.machine())
    kept = ticket_writer.kept(config.state)
    of = ticket_facts.remembers(world, {})
    facts = ticket_facts.gather(config.state, world, of, kept, now)
    if key not in facts:
        print(f"Nobody works on {key}, as far as this machine knows. A thread belongs to a ticket if its order, its title or its record names it.")  # fmt: skip
        return 1
    if closed := _closed(key):
        print(closed)
    want = ticket_shows.shows(facts[key], now)
    for name, text in want.fields.items():
        if text:
            print(f"{name.replace('_', ' ').capitalize()}\n  " + text.replace("\n", "\n  "))  # fmt: skip
    for one in want.points:
        print(f"  [{'x' if one.done else ' '}] {one.title}")
    return 0


def _status(config: paths.HarnessPaths, now: float, as_json: bool) -> int:
    world = desk.world(config.state, threads.machine())
    kept = ticket_writer.kept(config.state)
    mine = {key: one for key, one in kept.items() if ticket_of.KEY.fullmatch(key)}
    place = kept.get("\tplace", {})
    if as_json:
        print(json.dumps({"writes": ticket_writer.writes(config.state, world), "tickets": mine, "left_alone": place.get("alone", [])}))  # fmt: skip
        return 0
    if not ticket_writer.writes(config.state, world):
        name = next(iter(older_board._boards(config.state, world)), "")  # pyright: ignore[reportPrivateUsage]
        told = world.told.get(name, ("", 0.0))[0]
        print(f"The tickets are written on {told or 'another machine'}." if name else "Nobody writes the tickets: no machine that this one has heard from has the list of private names.")  # fmt: skip
        return 0
    late = {key: one for key, one in mine.items() if one.get("failed")}
    written = [one for one in mine.values() if one.get("writes")]
    print(f"This machine writes the tickets. {len(written)} have something from it.")
    for key, one in sorted(late.items()):
        print(f"  {key} hasn't taken what happened for {since(now - one['failed'])}: {one.get('why', '')}")  # fmt: skip
    if alone := place.get("alone"):
        print(f"Left alone: {', '.join(alone)}. `harness tickets take KEY` ends that.")
    return 0


def run(argv: Sequence[str]) -> int:
    if [*argv] == ["stay"]:
        ticket_stays.stay(ticket_stays.LIFE_S)
        return 0
    parser = argparse.ArgumentParser(prog="harness tickets", description=__doc__)
    parser.add_argument("--json", action="store_true")
    does = parser.add_subparsers(dest="do", metavar="{show,leave,take}")
    show = does.add_parser("show", help="what would stand on this ticket now")
    show.add_argument("key", metavar="ABC-12")
    leave = does.add_parser("leave", help="write nothing on the tickets of this project until somebody takes it back")  # fmt: skip
    leave.add_argument("project", metavar="ABC")
    take = does.add_parser("take", help="write on the tickets of this project again")
    take.add_argument("project", metavar="ABC")
    args = parser.parse_args(argv)
    config, now = paths.resolve(), time.time()
    if args.do == "show":
        return _show(config, _key(args.key), now)
    if args.do in ("leave", "take"):
        project = _project(args.project)
        ticket_writer.left_alone(config.state, project, args.do == "leave", now)
        print(f"The tickets of {project} are left alone until `harness tickets take {project}`. This holds where they are written." if args.do == "leave" else f"The tickets of {project} show by themselves again what is happening.")  # fmt: skip
        return 0
    return _status(config, now, args.json)
